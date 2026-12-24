#
#    See the file LICENSE.txt for your full rights.
#
"""Hermetic tests for weewx-airlink.  No network access: everything from the
fetch stack down is exercised with mocks, and the xtype SQL paths run
against an in-memory SQLite database."""

import ast
import contextlib
import copy
import datetime
import importlib
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest

from typing import Any, Dict, List
from unittest import mock

from Cheetah.Compiler import Compiler
from Cheetah.NameMapper import NotFound
from Cheetah.Template import Template

import configobj

import weeutil.config
import weeutil.logger
import weeutil.weeutil
import weewx
import weewx.accum
import weewx.cheetahgenerator
import weewx.manager
import weewx.reportengine
import weewx.station
import weewx.tags
import weewx.units
import weewx.xtypes

import user.airlink

from user.airlink import AirLink, AQI, Concentrations, Configuration, Source, past_spans

log = logging.getLogger(__name__)

# Set up logging using the defaults.
weeutil.logger.setup('test_config', {})

class Terminate(Exception):
    """Stands in for weewxd's shutdown exception: installed as the running
    weewxd's class for a test's duration by weewxd_running.  The extension
    recognizes the running weewxd's own class, not the name."""

class Impostor(Exception):
    """Another module's class that happens to be called Terminate."""

Impostor.__name__ = 'Terminate'

@contextlib.contextmanager
def weewxd_running(where='weewxd'):
    """A weewxd whose Terminate is this file's, in sys.modules under
    `where`: 'weewxd' as the console script has it, '__main__' as the
    script launch has it."""
    if where == '__main__':
        with mock.patch.object(sys.modules['__main__'], 'Terminate', Terminate, create=True):
            yield
        return
    if 'weewxd' in sys.modules:           # the real one, imported by something
        with mock.patch.object(sys.modules['weewxd'], 'Terminate', Terminate, create=True):
            yield
        return
    module = types.ModuleType('weewxd')
    module.Terminate = Terminate          # type: ignore[attr-defined]
    sys.modules['weewxd'] = module
    try:
        yield
    finally:
        del sys.modules['weewxd']

# A type-6 /v1/current_conditions response as captured from a real AirLink.
VALID_RESPONSE: Dict[str, Any] = {
    'data': {
        'did': '001D0A100214',
        'name': 'paloaltoweather.com',
        'ts': 1600485172,
        'conditions': [{
            'lsid': 347825,
            'data_structure_type': 6,
            'temp': 70.8,
            'hum': 67.6,
            'dew_point': 59.5,
            'wet_bulb': 62.8,
            'heat_index': 70.9,
            'pm_1_last': 4,
            'pm_2p5_last': 9,
            'pm_10_last': 11,
            'pm_1': 5.43,
            'pm_2p5': 8.23,
            'pm_2p5_last_1_hour': 8.91,
            'pm_2p5_last_3_hours': 9.09,
            'pm_2p5_last_24_hours': 9.09,
            'pm_2p5_nowcast': 8.96,
            'pm_10': 11.90,
            'pm_10_last_1_hour': 12.54,
            'pm_10_last_3_hours': 13.11,
            'pm_10_last_24_hours': 13.11,
            'pm_10_nowcast': 12.84,
            'last_report_time': 1600485172,
            'pct_pm_data_last_1_hour': 100,
            'pct_pm_data_last_3_hours': 91,
            'pct_pm_data_nowcast': 22,
            'pct_pm_data_last_24_hours': 11,
        }],
    },
    'error': None,
}

def valid_response(last_report_time=None):
    """A deep copy of VALID_RESPONSE; by default the reading is fresh."""
    if last_report_time is None:
        last_report_time = int(time.time()) - 10
    j = copy.deepcopy(VALID_RESPONSE)
    j['data']['conditions'][0]['last_report_time'] = last_report_time
    return j

def conditions(j):
    return j['data']['conditions'][0]

def minimal_response():
    """A fresh AirLink (or one just rebooted) reports null for everything
    but the instantaneous fields; lsid can be null too."""
    j = valid_response()
    c = conditions(j)
    c['lsid'] = None
    for name in ['pm_1', 'pm_2p5', 'pm_2p5_last_1_hour', 'pm_2p5_last_3_hours',
                 'pm_2p5_last_24_hours', 'pm_2p5_nowcast', 'pm_10',
                 'pm_10_last_1_hour', 'pm_10_last_3_hours',
                 'pm_10_last_24_hours', 'pm_10_nowcast']:
        c[name] = None
    for name in ['pct_pm_data_last_1_hour', 'pct_pm_data_last_3_hours',
                 'pct_pm_data_nowcast', 'pct_pm_data_last_24_hours']:
        c[name] = None
    return j

def type_5_response(last_report_time=None):
    """A type-5 response (early firmware): pm_10p0* field names."""
    j = valid_response(last_report_time)
    c = conditions(j)
    c['data_structure_type'] = 5
    for suffix in ['', '_last_1_hour', '_last_3_hours', '_last_24_hours',
                   '_nowcast']:
        c['pm_10p0' + suffix] = c.pop('pm_10' + suffix)
    return j

class FakeResponse:
    """Just enough of requests.Response for collect_data."""
    def __init__(self, j, status_error=None):
        self._j = j
        self._status_error = status_error
    def raise_for_status(self):
        if self._status_error is not None:
            raise self._status_error
    def json(self):
        return self._j

class FakeDBManager:
    """Just enough of weewx.manager.Manager for the AQI xtype: a table name
    plus getSql/genSql running against a real SQLite connection."""
    def __init__(self, conn, table_name='archive'):
        self.conn = conn
        self.table_name = table_name
    def getSql(self, sql, sqlargs=()):
        return self.conn.execute(sql, sqlargs).fetchone()
    def genSql(self, sql, sqlargs=()):
        yield from self.conn.execute(sql, sqlargs)

def make_cfg(sources=None, archive_interval=300, concentrations=None):
    return Configuration(
        lock             = threading.Lock(),
        concentrations   = concentrations,
        stale_since      = None,
        archive_interval = archive_interval,
        poll_interval    = 5,
        sources          = sources if sources is not None else [])

def answer(value=None, reachable=True):
    """A ProxyAnswer for mocking the fetch layer."""
    return user.airlink.ProxyAnswer(reachable=reachable, value=value)

def make_source(name='Sensor1', enable=True, hostname='host', is_proxy=False, **kwargs):
    d = {'enable': enable, 'hostname': hostname}
    d.update(kwargs)
    return Source({name: d}, name, is_proxy)

def fresh_concentrations(**overrides):
    kwargs = dict(
        timestamp      = time.time(),
        pm_1_last      = 4.0,
        pm_2p5_last    = 9.0,
        pm_10_last     = 11.0,
        pm_1           = 5.43,
        pm_2p5         = 8.23,
        pm_10          = 11.9,
        pm_2p5_nowcast = 8.96,
        pm_10_nowcast  = 12.84,
        hum            = 67.6,
        temp           = 70.8)
    kwargs.update(overrides)
    return Concentrations(**kwargs)

#             U.S. EPA PM2.5 AQI (May 2024 AirNow TAD)
#
#  AQI Category  AQI Value  24-hr PM2.5
# Good             0 -  50    0.0 -   9.0
# Moderate        51 - 100    9.1 -  35.4
# USG            101 - 150   35.5 -  55.4
# Unhealthy      151 - 200   55.5 - 125.4
# Very Unhealthy 201 - 300  125.5 - 225.4
# Hazardous      301 - 500  225.5 - 325.4
#
# Above 325.4, AQI values continue past 500 on the same (Hazardous) slope;
# there is no upper cap.

class TestComputeAqi(unittest.TestCase):

    def test_good(self):
        self.assertEqual(AQI.compute_pm2_5_aqi(0.0), 0)
        self.assertEqual(AQI.compute_pm2_5_aqi(6.0), 33)
        self.assertEqual(AQI.compute_pm2_5_aqi(9.0), 50)
        # 9.099 is truncated to 9.0
        self.assertEqual(AQI.compute_pm2_5_aqi(9.099), 50)

    def test_moderate(self):
        self.assertEqual(AQI.compute_pm2_5_aqi(9.1), 51)
        self.assertEqual(AQI.compute_pm2_5_aqi(21.8), 75)
        self.assertEqual(AQI.compute_pm2_5_aqi(35.4), 100)
        self.assertEqual(AQI.compute_pm2_5_aqi(35.499), 100)

    def test_usg(self):
        self.assertEqual(AQI.compute_pm2_5_aqi(35.5), 101)
        self.assertEqual(AQI.compute_pm2_5_aqi(45.4), 125)
        self.assertEqual(AQI.compute_pm2_5_aqi(55.4), 150)

    def test_unhealthy(self):
        self.assertEqual(AQI.compute_pm2_5_aqi(55.5), 151)
        self.assertEqual(AQI.compute_pm2_5_aqi(90.5), 176)
        self.assertEqual(AQI.compute_pm2_5_aqi(125.4), 200)

    def test_very_unhealthy(self):
        self.assertEqual(AQI.compute_pm2_5_aqi(125.5), 201)
        self.assertEqual(AQI.compute_pm2_5_aqi(175.4), 250)
        self.assertEqual(AQI.compute_pm2_5_aqi(225.4), 300)

    def test_hazardous(self):
        # Per the May 2024 AirNow TAD (breakpoint-table footnote 4), the
        # concentration for AQI 500 is 325.4: slope 199 AQI per 99.9 ug/m^3.
        self.assertEqual(AQI.compute_pm2_5_aqi(225.5), 301)
        self.assertEqual(AQI.compute_pm2_5_aqi(275.4), 400)
        self.assertEqual(AQI.compute_pm2_5_aqi(325.4), 500)

    def test_above_500_extrapolates_hazardous_slope(self):
        # The TAD FAQ: values above 500 are "based on the same linear slope
        # as the AQI values between 301 and 500".  No upper cap.
        self.assertEqual(AQI.compute_pm2_5_aqi(375.0), 599)
        self.assertEqual(AQI.compute_pm2_5_aqi(425.0), 698)
        self.assertEqual(AQI.compute_pm2_5_aqi(1000.0), 1844)

    def test_negative_concentration_maps_to_zero(self):
        # A (bogus) negative concentration must not map below 0.
        self.assertEqual(AQI.compute_pm2_5_aqi(-5.0), 0)

class TestComputeAqiColor(unittest.TestCase):

    GREEN  = 228 << 8
    YELLOW = (255 << 16) + (255 << 8)
    ORANGE = (255 << 16) + (126 << 8)
    RED    = 255 << 16
    PURPLE = (143 << 16) + (63 << 8) + 151
    MAROON = (126 << 16) + 35

    def test_category_boundaries(self):
        for aqi, expected in [
                (  0, self.GREEN),  ( 25, self.GREEN),  ( 50, self.GREEN),
                ( 51, self.YELLOW), ( 75, self.YELLOW), (100, self.YELLOW),
                (101, self.ORANGE), (125, self.ORANGE), (150, self.ORANGE),
                (151, self.RED),    (175, self.RED),    (200, self.RED),
                (201, self.PURPLE), (250, self.PURPLE), (300, self.PURPLE),
                (301, self.MAROON), (400, self.MAROON), (500, self.MAROON),
                # Above 500 is still Hazardous/Maroon.
                (501, self.MAROON), (750, self.MAROON)]:
            self.assertEqual(AQI.compute_pm2_5_aqi_color(aqi), expected,
                             'wrong color for AQI %d' % aqi)

class TestIsType(unittest.TestCase):

    def test_matching_type(self):
        self.assertTrue(user.airlink.is_type({'a': 1}, int, 'a'))
        self.assertTrue(user.airlink.is_type({'a': 1.5}, float, 'a'))

    def test_wrong_type(self):
        self.assertFalse(user.airlink.is_type({'a': 'nan'}, int, 'a'))
        self.assertFalse(user.airlink.is_type({'a': 1.5}, int, 'a'))
        self.assertFalse(user.airlink.is_type({'a': '1.5'}, float, 'a'))

    def test_an_int_is_a_float(self):
        """JSON has one number type: 9.0 serializes as 9, and arrives as an
        int.  A field read as a float must take it."""
        self.assertTrue(user.airlink.is_type({'a': 9}, float, 'a'))
        self.assertTrue(user.airlink.is_type({'a': 0}, float, 'a'))

    def test_a_bool_is_never_a_number(self):
        """Python counts True as an int; a sensor or proxy that sends
        true for a reading has sent garbage."""
        for t in (int, float):
            self.assertFalse(user.airlink.is_type({'a': True}, t, 'a'), t)
            self.assertFalse(user.airlink.is_type({'a': False}, t, 'a', none_ok=True), t)
        self.assertTrue(user.airlink.is_type({'a': True}, bool, 'a'))

    def test_none_ok(self):
        self.assertTrue(user.airlink.is_type({'a': None}, int, 'a', none_ok=True))
        self.assertFalse(user.airlink.is_type({'a': None}, int, 'a'))

    def test_missing_key(self):
        self.assertFalse(user.airlink.is_type({'a': 1}, int, 'zz'))

    def test_exception_swallowed(self):
        class Exploder:
            def __getitem__(self, key):
                raise RuntimeError('boom')
        self.assertFalse(user.airlink.is_type(Exploder(), int, 'a'))

class TestConvertType5To6(unittest.TestCase):

    def test_conversion(self):
        j = type_5_response(1601320120)
        user.airlink.convert_data_structure_type_5_to_6(j)
        c = conditions(j)
        self.assertEqual(c['data_structure_type'], 6)
        self.assertEqual(c['pm_10'], 11.90)
        self.assertEqual(c['pm_10_last_1_hour'], 12.54)
        self.assertEqual(c['pm_10_last_3_hours'], 13.11)
        self.assertEqual(c['pm_10_last_24_hours'], 13.11)
        self.assertEqual(c['pm_10_nowcast'], 12.84)
        # The type-5 names are nulled out.
        self.assertIsNone(c['pm_10p0'])
        self.assertIsNone(c['pm_10p0_nowcast'])
        sane, reason = user.airlink.is_sane(j)
        self.assertTrue(sane, reason)

    def test_missing_field_swallowed(self):
        # A malformed type-5 record must not raise; the sanity check
        # rejects it afterwards.
        j = type_5_response()
        del conditions(j)['pm_10p0']
        user.airlink.convert_data_structure_type_5_to_6(j)
        self.assertEqual(conditions(j)['data_structure_type'], 5)
        sane, _ = user.airlink.is_sane(j)
        self.assertFalse(sane)

class TestIsSane(unittest.TestCase):

    def test_valid_response(self):
        sane, reason = user.airlink.is_sane(valid_response())
        self.assertTrue(sane, reason)

    def test_minimal_response(self):
        # Nullable fields (lsid, averages, pct_pm_data_*) may all be null.
        sane, reason = user.airlink.is_sane(minimal_response())
        self.assertTrue(sane, reason)

    def test_fractional_last_readings_are_sane(self):
        """The AirLink sends pm_*_last as whole numbers, but an
        airlink-proxy archive record averages them and may serve the
        fraction.  Rejected, every backfilled record was dropped as not
        sane."""
        j = valid_response()
        for name, value in [('pm_1_last', 4.5), ('pm_2p5_last', 9.25), ('pm_10_last', 11.0)]:
            conditions(j)[name] = value
        sane, reason = user.airlink.is_sane(j)
        self.assertTrue(sane, reason)

    def test_non_finite_numbers_are_not_sane(self):
        """Python's JSON parser turns NaN and Infinity into floats, and a
        400-digit integer into an int no float can hold; the AQI calculation
        raises on each -- on weewxd's main thread, when the reading reaches a
        loop packet.  A reading carrying one is garbage, in a whole-number
        field or a decimal one."""
        for name in ('pm_2p5_last', 'pm_2p5'):
            for value in ('NaN', 'Infinity', '-Infinity', '1' + '0' * 400):
                with self.subTest(name=name, value=value):
                    j = valid_response()
                    conditions(j)[name] = json.loads(value)
                    sane, reason = user.airlink.is_sane(j)
                    self.assertFalse(sane)
                    self.assertIn(name, reason)

    def test_a_concentration_beyond_the_ceiling_is_not_sane(self):
        """A finite but enormous PM value passes the type checks, then
        overflows in the AQI calculation.  Anything beyond PM_CEILING, either
        way from zero, is rejected; the ceiling itself is accepted, and its
        AQI computes."""
        ceiling = user.airlink.PM_CEILING
        for name in ('pm_2p5_last', 'pm_10_nowcast'):
            for value in (1.7e308, -1.7e308, ceiling + 1, -ceiling - 1):
                with self.subTest(name=name, value=value):
                    j = valid_response()
                    conditions(j)[name] = value
                    sane, reason = user.airlink.is_sane(j)
                    self.assertFalse(sane)
                    self.assertIn(name, reason)
        j = valid_response()
        conditions(j)['pm_2p5_last'] = ceiling
        sane, reason = user.airlink.is_sane(j)
        self.assertTrue(sane, reason)
        AQI.compute_pm2_5_aqi_color(AQI.compute_pm2_5_aqi(ceiling))

    def test_a_bool_last_reading_is_not_sane(self):
        j = valid_response()
        conditions(j)['pm_2p5_last'] = True
        sane, reason = user.airlink.is_sane(j)
        self.assertFalse(sane)
        self.assertIn('pm_2p5_last', reason)

    def test_error_response(self):
        j = valid_response()
        j['error'] = {'code': 409, 'message': 'Error'}
        sane, reason = user.airlink.is_sane(j)
        self.assertFalse(sane)
        self.assertIn('Error', reason)

    def test_missing_data(self):
        sane, reason = user.airlink.is_sane({'data': None, 'error': None})
        self.assertFalse(sane)
        self.assertIn('data', reason)

    def test_bad_name(self):
        j = valid_response()
        j['data']['name'] = None
        sane, reason = user.airlink.is_sane(j)
        self.assertFalse(sane)
        self.assertIn('name', reason)

    def test_bad_ts(self):
        j = valid_response()
        j['data']['ts'] = 'abc'
        sane, reason = user.airlink.is_sane(j)
        self.assertFalse(sane)
        self.assertIn('ts', reason)

    def test_bad_conditions(self):
        j = valid_response()
        j['data']['conditions'] = None
        sane, reason = user.airlink.is_sane(j)
        self.assertFalse(sane)
        self.assertIn('conditions', reason)

    def test_empty_conditions(self):
        j = valid_response()
        j['data']['conditions'] = []
        sane, reason = user.airlink.is_sane(j)
        self.assertFalse(sane)
        self.assertIn('one element', reason)

    def test_unconverted_type_5(self):
        # data_structure_type 5 must be converted before the sanity check.
        sane, reason = user.airlink.is_sane(type_5_response())
        self.assertFalse(sane)
        self.assertIn('data_structure_type', reason)

    def test_bad_data_structure_type(self):
        j = valid_response()
        conditions(j)['data_structure_type'] = 'abc'
        sane, reason = user.airlink.is_sane(j)
        self.assertFalse(sane)
        self.assertIn('data_structure_type', reason)

    def test_bad_lsid(self):
        j = valid_response()
        conditions(j)['lsid'] = 'abc'
        sane, reason = user.airlink.is_sane(j)
        self.assertFalse(sane)
        self.assertIn('lsid', reason)

    def test_missing_last_report_time(self):
        j = valid_response()
        del conditions(j)['last_report_time']
        sane, reason = user.airlink.is_sane(j)
        self.assertFalse(sane)
        self.assertIn('last_report_time', reason)

    def test_bad_pm_last(self):
        j = valid_response()
        conditions(j)['pm_2p5_last'] = 'nan'
        sane, reason = user.airlink.is_sane(j)
        self.assertFalse(sane)
        self.assertEqual(reason, 'Missing or malformed "pm_2p5_last" field')

    def test_null_pm_last_ok(self):
        j = valid_response()
        conditions(j)['pm_2p5_last'] = None
        sane, reason = user.airlink.is_sane(j)
        self.assertTrue(sane, reason)

    def test_bad_temp(self):
        j = valid_response()
        conditions(j)['temp'] = 'nan'
        sane, reason = user.airlink.is_sane(j)
        self.assertFalse(sane)
        self.assertIn('temp', reason)

    def test_null_hum_not_ok(self):
        j = valid_response()
        conditions(j)['hum'] = None
        sane, reason = user.airlink.is_sane(j)
        self.assertFalse(sane)
        self.assertIn('hum', reason)

    def test_bad_concentration(self):
        j = valid_response()
        conditions(j)['pm_1'] = 'abc'
        sane, reason = user.airlink.is_sane(j)
        self.assertFalse(sane)
        self.assertEqual(reason, 'Missing or malformed "pm_1" field')

class TestCollectData(unittest.TestCase):

    def collect(self, response, archive_interval=300):
        with mock.patch('user.airlink.requests.get', return_value=response):
            return user.airlink.collect_data('airlink.example', 80, 10,
                                             archive_interval)

    def test_successful_fetch(self):
        j = valid_response()
        record = self.collect(FakeResponse(j))
        self.assertIsNotNone(record)
        self.assertEqual(record['dateTime'], conditions(j)['last_report_time'])
        self.assertEqual(record['usUnits'], weewx.US)
        # The instantaneous fields land under WeeWX names...
        self.assertEqual(record['pm1_0'], 4)
        self.assertEqual(record['pm2_5'], 9)
        self.assertEqual(record['pm10_0'], 11)
        # ...and the whole Davis family is copied through.
        self.assertEqual(record['pm_2p5'], 8.23)
        self.assertEqual(record['pm_2p5_nowcast'], 8.96)
        self.assertEqual(record['pm_10_nowcast'], 12.84)
        self.assertEqual(record['temp'], 70.8)
        self.assertEqual(record['hum'], 67.6)

    def test_type_5_response_converted(self):
        record = self.collect(FakeResponse(type_5_response()))
        self.assertIsNotNone(record)
        self.assertEqual(record['pm_10'], 11.90)
        self.assertEqual(record['pm_10_nowcast'], 12.84)

    def test_device_error_returns_none(self):
        j = valid_response()
        j['error'] = {'code': 409, 'message': 'Error'}
        self.assertIsNone(self.collect(FakeResponse(j)))

    def test_insane_reading_returns_none(self):
        j = valid_response()
        conditions(j)['pm_1'] = 'abc'
        self.assertIsNone(self.collect(FakeResponse(j)))

    def test_old_reading_returns_none(self):
        j = valid_response(int(time.time()) - 301)
        self.assertIsNone(self.collect(FakeResponse(j)))

    def test_reboot_reading_returns_none(self):
        # After a reboot (before time sync), last_report_time is seconds
        # since boot and the averages are null.
        j = minimal_response()
        conditions(j)['last_report_time'] = 100
        self.assertIsNone(self.collect(FakeResponse(j)))

    def test_connection_error_returns_none(self):
        import requests
        with mock.patch('user.airlink.requests.get',
                        side_effect=requests.exceptions.ConnectionError('no route')):
            self.assertIsNone(
                user.airlink.collect_data('airlink.example', 80, 10, 300))

    def test_http_error_returns_none(self):
        import requests
        resp = FakeResponse(None, status_error=requests.exceptions.HTTPError('500'))
        self.assertIsNone(self.collect(resp))

    def test_malformed_json_returns_none(self):
        # A response without 'data' raises deep in collect_data; the broad
        # handler turns it into None.
        self.assertIsNone(self.collect(FakeResponse({'error': None})))

    def test_falsy_response_returns_none(self):
        class FalsyResponse(FakeResponse):
            def __bool__(self):
                return False
        self.assertIsNone(self.collect(FalsyResponse(valid_response())))

class TestPopulateRecord(unittest.TestCase):

    def test_all_fields(self):
        j = valid_response(1600485172)
        record = user.airlink.populate_record(1600485172, j)
        self.assertEqual(record['dateTime'], 1600485172)
        self.assertEqual(record['usUnits'], weewx.US)
        # The instantaneous readings land under the WeeWX column names.
        self.assertEqual(record['pm1_0'], 4)
        self.assertEqual(record['pm2_5'], 9)
        self.assertEqual(record['pm10_0'], 11)
        for name in ['last_report_time', 'temp', 'hum', 'dew_point',
                     'wet_bulb', 'heat_index', 'pct_pm_data_last_1_hour',
                     'pct_pm_data_last_3_hours', 'pct_pm_data_nowcast',
                     'pct_pm_data_last_24_hours', 'pm_1', 'pm_1_last',
                     'pm_2p5', 'pm_2p5_last', 'pm_2p5_last_1_hour',
                     'pm_2p5_last_3_hours', 'pm_2p5_last_24_hours',
                     'pm_2p5_nowcast', 'pm_10', 'pm_10_last',
                     'pm_10_last_1_hour', 'pm_10_last_3_hours',
                     'pm_10_last_24_hours', 'pm_10_nowcast']:
            self.assertEqual(record[name], conditions(j)[name], name)

    def test_missing_fields_are_none(self):
        j = valid_response()
        del conditions(j)['pm_2p5_nowcast']
        record = user.airlink.populate_record(1600485172, j)
        self.assertIsNone(record['pm_2p5_nowcast'])

class TestTerminatePassThrough(unittest.TestCase):
    """weewxd stops by raising Terminate from its SIGTERM handler inside
    whatever the main thread is executing.  The broad exception handlers on
    main-thread paths must hand it back.  The guard recognizes the running
    weewxd's own class, so these tests install a stand-in with
    weewxd_running; one checks the real weewxd's class is seen."""

    def test_the_shutdown_is_the_running_weewxds_terminate(self):
        """The guard asks the running weewxd for its class -- __main__ when
        weewxd.py runs as a script, weewxd under the console script --
        rather than matching the name."""
        reraise = user.airlink.reraise_if_terminate
        reraise(Terminate())                    # no weewxd running: not the shutdown
        for where in ('__main__', 'weewxd'):
            with self.subTest(where=where):
                with weewxd_running(where):
                    with self.assertRaises(Terminate):
                        reraise(Terminate())
                    with self.assertRaises(Terminate):
                        reraise(type('Subclass', (Terminate,), {})())
                    reraise(Impostor())         # the name alone is not it
                    reraise(ValueError('Terminate'))
                reraise(Terminate())            # and gone with the module

    def test_the_installed_weewxds_terminate_is_recognized(self):
        """Against the real thing, not the stand-in: the venv's weewxd
        defines the class weewxd's main loop catches.  A WeeWX release that
        moved or renamed it would otherwise disarm the guard with every other
        test green.  Removed from sys.modules again afterwards, so no later
        test sees the real class where it expects the stand-in."""
        fresh = 'weewxd' not in sys.modules
        try:
            import weewxd
            self.assertTrue(issubclass(weewxd.Terminate, Exception))
            with self.assertRaises(weewxd.Terminate):
                user.airlink.reraise_if_terminate(weewxd.Terminate())
            # The stand-in is not it while the real one is installed.
            user.airlink.reraise_if_terminate(Terminate())
        finally:
            if fresh:
                sys.modules.pop('weewxd', None)

    def test_the_guard_only_trusts_a_class(self):
        """A module whose Terminate is not an exception class is skipped
        rather than tripped over."""
        with mock.patch.dict(sys.modules, {'weewxd': types.SimpleNamespace(Terminate='x')}), \
                mock.patch.object(sys.modules['__main__'], 'Terminate', int, create=True):
            user.airlink.reraise_if_terminate(Terminate())

    def test_collect_data_treats_a_namesake_as_a_failure(self):
        """A library exception that happens to be called Terminate is not
        the shutdown: it is logged away like any other failure."""
        with weewxd_running(), \
                mock.patch('user.airlink.requests.get', side_effect=Impostor('not weewxd')):
            self.assertIsNone(user.airlink.collect_data('airlink.example', 80, 10, 300))

    def test_collect_data_passes_terminate_through(self):
        with mock.patch('user.airlink.requests.get', side_effect=Terminate()):
            with weewxd_running(), self.assertRaises(Terminate):
                user.airlink.collect_data('airlink.example', 80, 10, 300)

    def test_collect_data_swallows_other_exceptions(self):
        with mock.patch('user.airlink.requests.get', side_effect=RuntimeError('boom')):
            self.assertIsNone(
                user.airlink.collect_data('airlink.example', 80, 10, 300))

    def test_is_type_passes_terminate_through(self):
        class Exploder:
            def __getitem__(self, key):
                raise Terminate()
        with weewxd_running(), self.assertRaises(Terminate):
            user.airlink.is_type(Exploder(), int, 'x')

    def test_convert_passes_terminate_through(self):
        class Exploder:
            def __getitem__(self, key):
                raise Terminate()
        with weewxd_running(), self.assertRaises(Terminate):
            user.airlink.convert_data_structure_type_5_to_6({'data': Exploder()})

    def test_convert_swallows_other_exceptions(self):
        self.assertIsNone(
            user.airlink.convert_data_structure_type_5_to_6({'data': None}))

class TestConfigureSources(unittest.TestCase):

    def test_sensors_in_order(self):
        config = {
            'Sensor1': {'enable': True,  'hostname': 's1'},
            'Sensor2': {'enable': False, 'hostname': 's2'},
            'Sensor3': {'enable': True,  'hostname': 's3'},
        }
        sources = AirLink.configure_sources(config)
        self.assertEqual([s.hostname for s in sources], ['s1', 's2', 's3'])

    def test_numbering_must_be_consecutive(self):
        config = {
            'Sensor1': {'enable': True, 'hostname': 's1'},
            'Sensor3': {'enable': True, 'hostname': 's3'},
        }
        sources = AirLink.configure_sources(config)
        self.assertEqual([s.hostname for s in sources], ['s1'])

    def test_defaults(self):
        # Two seconds, the value install.py has shown for a sensor since
        # 2020; TestInstallerConfig pins the two together.
        s = Source({'Sensor1': {'hostname': 'h'}}, 'Sensor1', False)
        self.assertFalse(s.is_proxy)
        self.assertEqual(s.port, 80)
        self.assertEqual(s.timeout, 2)
        # enable defaults to False, and parses strings.
        self.assertFalse(s.enable)
        s = Source({'Sensor1': {'hostname': 'h', 'enable': 'true'}}, 'Sensor1', False)
        self.assertTrue(s.enable)

    def test_proxy_defaults(self):
        # A proxy answers on 8040 and is expected to answer fast, since it
        # reads from its own database rather than from the sensor.
        s = Source({'Proxy1': {'hostname': 'h'}}, 'Proxy1', True)
        self.assertTrue(s.is_proxy)
        self.assertEqual(s.port, 8040)
        self.assertEqual(s.timeout, 1)

    def test_explicit_values_override_both_kinds(self):
        s = Source({'Proxy1': {'hostname': 'h', 'port': '9000', 'timeout': '7'}}, 'Proxy1', True)
        self.assertEqual(s.port, 9000)
        self.assertEqual(s.timeout, 7)
        s = Source({'Sensor1': {'hostname': 'h', 'port': '8080', 'timeout': '3'}}, 'Sensor1', False)
        self.assertEqual(s.port, 8080)
        self.assertEqual(s.timeout, 3)

    def test_proxies_come_before_sensors(self):
        config = {
            'Sensor1': {'enable': True, 'hostname': 's1'},
            'Proxy1' : {'enable': True, 'hostname': 'p1'},
            'Proxy2' : {'enable': True, 'hostname': 'p2'},
        }
        sources = AirLink.configure_sources(config)
        self.assertEqual([s.hostname for s in sources], ['p1', 'p2', 's1'])
        self.assertEqual([s.is_proxy for s in sources], [True, True, False])

    def test_proxy_numbering_must_be_consecutive(self):
        config = {
            'Proxy1' : {'enable': True, 'hostname': 'p1'},
            'Proxy3' : {'enable': True, 'hostname': 'p3'},
            'Sensor1': {'enable': True, 'hostname': 's1'},
        }
        sources = AirLink.configure_sources(config)
        self.assertEqual([s.hostname for s in sources], ['p1', 's1'])

    def test_sensors_only_is_unchanged(self):
        # The existing [[SensorN]]-only configuration keeps working untouched.
        config = {'Sensor1': {'enable': True, 'hostname': 's1'}}
        sources = AirLink.configure_sources(config)
        self.assertEqual([s.hostname for s in sources], ['s1'])
        self.assertEqual([s.is_proxy for s in sources], [False])

class TestConcentrationsTimestamp(unittest.TestCase):
    """is_sane permits a null last_report_time, which is what dateTime is
    built from.  get_concentrations runs on the MAIN thread at startup, where
    an escaping exception stops weewxd from starting at all."""

    def test_a_reading_with_no_timestamp_is_ignored(self):
        cfg = make_cfg(sources=[make_source('Sensor1', hostname='s1')])
        record = user.airlink.populate_record(None, valid_response())
        with mock.patch('user.airlink.collect_data', return_value=record):
            self.assertIsNone(user.airlink.get_concentrations(cfg))

class TestGetConcentrations(unittest.TestCase):

    @staticmethod
    def fresh_record(**overrides):
        record = {
            'dateTime': int(time.time()) - 10,
            'pm_1_last': 4,
            'pm_2p5_last': 9,
            'pm_10_last': 11,
            'pm_1': 5.43,
            'pm_2p5': 8.23,
            'pm_10': 11.9,
            'pm_2p5_nowcast': 8.96,
            'pm_10_nowcast': 12.84,
            'hum': 67.6,
            'temp': 70.8,
        }
        record.update(overrides)
        return record

    def test_single_sensor(self):
        cfg = make_cfg(sources=[make_source()])
        record = self.fresh_record()
        with mock.patch('user.airlink.collect_data', return_value=record):
            c = user.airlink.get_concentrations(cfg)
        self.assertIsNotNone(c)
        self.assertEqual(c.timestamp, record['dateTime'])
        self.assertEqual(c.pm_1_last, 4)
        self.assertEqual(c.pm_2p5_last, 9)
        self.assertEqual(c.pm_10_last, 11)
        self.assertEqual(c.pm_2p5, 8.23)
        self.assertEqual(c.pm_2p5_nowcast, 8.96)
        self.assertEqual(c.pm_10_nowcast, 12.84)
        self.assertEqual(c.temp, 70.8)
        self.assertEqual(c.hum, 67.6)

    def test_disabled_source_skipped(self):
        s1 = make_source('Sensor1', enable=False, hostname='s1')
        s2 = make_source('Sensor2', hostname='s2')
        cfg = make_cfg(sources=[s1, s2])
        with mock.patch('user.airlink.collect_data',
                        return_value=self.fresh_record()) as m:
            c = user.airlink.get_concentrations(cfg)
        self.assertIsNotNone(c)
        m.assert_called_once()
        self.assertEqual(m.call_args[0][0], 's2')

    def test_failing_source_falls_through_to_next(self):
        s1 = make_source('Sensor1', hostname='s1')
        s2 = make_source('Sensor2', hostname='s2')
        cfg = make_cfg(sources=[s1, s2])
        with mock.patch('user.airlink.collect_data',
                        side_effect=[None, self.fresh_record()]) as m:
            c = user.airlink.get_concentrations(cfg)
        self.assertIsNotNone(c)
        self.assertEqual(m.call_count, 2)

    def test_old_reading_ignored(self):
        cfg = make_cfg(sources=[make_source()])
        record = self.fresh_record(dateTime=int(time.time()) - 301)
        with mock.patch('user.airlink.collect_data', return_value=record):
            self.assertIsNone(user.airlink.get_concentrations(cfg))

    def test_no_sources_respond(self):
        cfg = make_cfg(sources=[make_source()])
        with mock.patch('user.airlink.collect_data', return_value=None):
            self.assertIsNone(user.airlink.get_concentrations(cfg))

class TestFillInPacket(unittest.TestCase):

    def test_all_fields_inserted(self):
        cfg = make_cfg(concentrations=fresh_concentrations())
        packet = {}
        AirLink.fill_in_packet(cfg, packet)
        self.assertEqual(packet['pm1_0'], 4.0)
        self.assertEqual(packet['pm2_5'], 9.0)
        self.assertEqual(packet['pm10_0'], 11.0)
        self.assertEqual(packet['pm2_5_aqi'], AQI.compute_pm2_5_aqi(9.0))
        self.assertEqual(packet['pm2_5_aqi_color'],
                         AQI.compute_pm2_5_aqi_color(packet['pm2_5_aqi']))
        # 1-minute averages.
        self.assertEqual(packet['pm1_0_1m'], 5.43)
        self.assertEqual(packet['pm2_5_1m'], 8.23)
        self.assertEqual(packet['pm10_0_1m'], 11.9)
        self.assertEqual(packet['pm2_5_1m_aqi'], AQI.compute_pm2_5_aqi(8.23))
        self.assertEqual(packet['pm2_5_1m_aqi_color'],
                         AQI.compute_pm2_5_aqi_color(packet['pm2_5_1m_aqi']))
        # NowCast.
        self.assertEqual(packet['pm2_5_nowcast'], 8.96)
        self.assertEqual(packet['pm2_5_nowcast_aqi'], AQI.compute_pm2_5_aqi(8.96))
        self.assertEqual(packet['pm2_5_nowcast_aqi_color'],
                         AQI.compute_pm2_5_aqi_color(packet['pm2_5_nowcast_aqi']))
        self.assertEqual(packet['pm10_0_nowcast'], 12.84)

    def test_one_minute_averages_fall_back_to_last(self):
        cfg = make_cfg(concentrations=fresh_concentrations(
            pm_1=None, pm_2p5=None, pm_10=None))
        packet = {}
        AirLink.fill_in_packet(cfg, packet)
        self.assertEqual(packet['pm1_0_1m'], 4.0)
        self.assertEqual(packet['pm2_5_1m'], 9.0)
        self.assertEqual(packet['pm10_0_1m'], 11.0)

    def test_missing_nowcast_not_substituted(self):
        cfg = make_cfg(concentrations=fresh_concentrations(
            pm_2p5_nowcast=None, pm_10_nowcast=None))
        packet = {}
        AirLink.fill_in_packet(cfg, packet)
        self.assertNotIn('pm2_5_nowcast', packet)
        self.assertNotIn('pm2_5_nowcast_aqi', packet)
        self.assertNotIn('pm2_5_nowcast_aqi_color', packet)
        self.assertNotIn('pm10_0_nowcast', packet)
        self.assertIn('pm2_5', packet)

    def test_missing_pm_2p5_last_skips_pm2_5(self):
        cfg = make_cfg(concentrations=fresh_concentrations(pm_2p5_last=None))
        packet = {}
        AirLink.fill_in_packet(cfg, packet)
        self.assertNotIn('pm2_5', packet)
        self.assertNotIn('pm2_5_aqi', packet)
        self.assertNotIn('pm2_5_aqi_color', packet)
        # The 1-minute average is unaffected.
        self.assertEqual(packet['pm2_5_1m'], 8.23)

    def test_all_readings_none_inserts_nothing(self):
        # A fresh timestamp but no readings at all (every pm field null):
        # nothing is inserted, and nothing crashes.
        cfg = make_cfg(concentrations=fresh_concentrations(
            pm_1_last=None, pm_2p5_last=None, pm_10_last=None,
            pm_1=None, pm_2p5=None, pm_10=None,
            pm_2p5_nowcast=None, pm_10_nowcast=None,
            hum=None, temp=None))
        packet = {}
        AirLink.fill_in_packet(cfg, packet)
        self.assertEqual(packet, {})

    def test_stale_concentrations_not_inserted(self):
        cfg = make_cfg(concentrations=fresh_concentrations(
            timestamp=time.time() - 301))
        packet = {}
        AirLink.fill_in_packet(cfg, packet)
        self.assertEqual(packet, {})

    def test_no_concentrations_not_inserted(self):
        cfg = make_cfg()
        packet = {}
        AirLink.fill_in_packet(cfg, packet)
        self.assertEqual(packet, {})

    def test_an_outage_is_logged_once_each_way_with_its_length(self):
        """ERROR when the readings go stale, nothing more while they stay
        stale, INFO with how long it lasted when a fresh one arrives, so an
        outage reads whole from the recovery line even when the ERROR line
        is in an earlier log."""
        clock = [1_000_000.0]
        cfg = make_cfg(concentrations=fresh_concentrations(timestamp=clock[0] - 301))
        packet = {}
        with mock.patch.object(user.airlink.time, 'time', lambda: clock[0]), \
                self.assertLogs('user.airlink', level='INFO') as logs:
            for _ in range(13):                 # stale a minute apart
                AirLink.fill_in_packet(cfg, {})
                clock[0] += 60
            with cfg.lock:
                cfg.concentrations = fresh_concentrations(timestamp=clock[0])
            AirLink.fill_in_packet(cfg, packet)
        self.assertEqual(logs.output, [
            'ERROR:user.airlink:Found no fresh concentrations to insert.',
            'INFO:user.airlink:Fresh concentrations available again after 13 min.'])
        self.assertIsNone(cfg.stale_since)
        self.assertIn('pm2_5', packet)

class TestAirLinkInit(unittest.TestCase):
    """Startup wiring: config parsing, xtype registration, poller launch.
    The engine is a mock and both the initial fetch and the poller thread
    are patched out, so nothing touches the network."""

    def test_startup_with_sources(self):
        engine = mock.Mock()
        engine.console.archive_interval = 300
        config = {
            'AirLink': {
                'Sensor1': {'enable': True, 'hostname': 'airlink1'},
                'Sensor2': {'enable': False, 'hostname': 'airlink2'},
            },
            'StdArchive': {'archive_interval': 300},
        }
        conc = fresh_concentrations()
        orig_xtypes = list(weewx.xtypes.xtypes)
        orig_accum_maps = list(weewx.accum.accum_dict.maps)
        try:
            with mock.patch('user.airlink.get_concentrations', return_value=conc) as gc, \
                 mock.patch('user.airlink.threading.Thread') as thread_cls:
                a = AirLink(engine, config)
            # The synchronous startup fetch ran and its result is stored.
            gc.assert_called_once()
            self.assertIs(a.cfg.concentrations, conc)
            self.assertEqual(a.cfg.archive_interval, 300)
            self.assertEqual(a.cfg.poll_interval, 5)
            self.assertEqual(len(a.cfg.sources), 2)   # disabled sources still parsed
            # The AQI xtype is registered, at the FRONT of the chain, ahead
            # of WeeWX 5's XTypeTable (see TestAggregateChainOrder).
            self.assertEqual(len(weewx.xtypes.xtypes), len(orig_xtypes) + 1)
            self.assertIsInstance(weewx.xtypes.xtypes[0], AQI)
            self.assertEqual(weewx.xtypes.xtypes[1:], orig_xtypes)
            # The accumulator extractors are registered.
            self.assertEqual(
                weewx.accum.accum_dict['pm2_5_aqi'],
                {'extractor': 'airlink_aqi'})
            # The poller thread was created as a daemon and started.
            _, kwargs = thread_cls.call_args
            self.assertTrue(kwargs['daemon'])
            self.assertEqual(kwargs['name'], 'AirLink')
            thread_cls.return_value.start.assert_called_once()
            # Bound to NEW_LOOP_PACKET.
            engine.bind.assert_called_once_with(weewx.NEW_LOOP_PACKET, a.new_loop_packet)
        finally:
            # Unregister anything this test added to the global xtypes list
            # and the global accumulator config.
            weewx.xtypes.xtypes[:] = orig_xtypes
            weewx.accum.accum_dict.maps[:] = orig_accum_maps

    def test_startup_without_sources_is_inoperable(self):
        engine = mock.Mock()
        engine.console.archive_interval = 300
        config = {
            'AirLink': {'Sensor1': {'enable': False, 'hostname': 'airlink1'}},
            'StdArchive': {'archive_interval': 300},
        }
        n_xtypes = len(weewx.xtypes.xtypes)
        with mock.patch('user.airlink.get_concentrations') as gc, \
             mock.patch('user.airlink.threading.Thread') as thread_cls:
            AirLink(engine, config)
        # No fetch, no xtype, no poller, no binding -- but no crash either.
        gc.assert_not_called()
        thread_cls.assert_not_called()
        engine.bind.assert_not_called()
        self.assertEqual(len(weewx.xtypes.xtypes), n_xtypes)

    def test_new_loop_packet_delegates_to_fill_in_packet(self):
        a = AirLink.__new__(AirLink)
        a.cfg = make_cfg(concentrations=fresh_concentrations())
        class Event:
            packet: Dict[str, Any] = {}
        event = Event()
        a.new_loop_packet(event)
        self.assertIn('pm2_5', event.packet)

class TestWeather(unittest.TestCase):
    """The temperatures and humidity that the AirLink measures."""

    CONCENTRATIONS = dict(temp=68.0, hum=67.6, dew_point=50.0,
                          heat_index=77.0, wet_bulb=59.0)

    def packet(self, unit_system, **overrides):
        packet = {'usUnits': unit_system}
        AirLink.fill_in_packet(make_cfg(concentrations=fresh_concentrations(
            **dict(self.CONCENTRATIONS, **overrides))), packet)
        return packet

    def test_us_packet(self):
        packet = self.packet(weewx.US)
        self.assertEqual(packet['airlink_temp'], 68.0)
        self.assertEqual(packet['airlink_dew_point'], 50.0)
        self.assertEqual(packet['airlink_heat_index'], 77.0)
        self.assertEqual(packet['airlink_wet_bulb'], 59.0)
        self.assertEqual(packet['airlink_hum'], 67.6)

    def test_metric_packets_get_celsius(self):
        for unit_system in (weewx.METRIC, weewx.METRICWX):
            packet = self.packet(unit_system)
            self.assertAlmostEqual(packet['airlink_temp'], 20.0)
            self.assertAlmostEqual(packet['airlink_dew_point'], 10.0)
            self.assertAlmostEqual(packet['airlink_heat_index'], 25.0)
            self.assertAlmostEqual(packet['airlink_wet_bulb'], 15.0)
            self.assertEqual(packet['airlink_hum'], 67.6)

    def test_missing_values_are_left_out(self):
        packet = self.packet(weewx.US, wet_bulb=None, hum=None)
        self.assertNotIn('airlink_wet_bulb', packet)
        self.assertNotIn('airlink_hum', packet)
        self.assertIn('airlink_temp', packet)

    def test_every_field_has_a_unit_group(self):
        groups = weewx.units.obs_group_dict
        self.assertEqual(groups['airlink_hum'], 'group_percent')
        for name in ('temp', 'dew_point', 'heat_index', 'wet_bulb'):
            self.assertEqual(groups['airlink_' + name], 'group_temperature')

class TestExtraVerbose(unittest.TestCase):

    def level_with(self, options):
        loggers = [user.airlink.log, user.airlink.logging.getLogger('urllib3')]
        levels = [logger.level for logger in loggers]
        try:
            for logger in loggers:
                logger.setLevel(user.airlink.logging.DEBUG)
            engine = mock.Mock()
            engine.console.archive_interval = 300
            AirLink(engine, {'AirLink': options,
                             'StdArchive': {'archive_interval': 300}})
            return [logger.level for logger in loggers]
        finally:
            for logger, level in zip(loggers, levels):
                logger.setLevel(level)

    def test_false_leaves_out_debug_messages(self):
        logging = user.airlink.logging
        self.assertEqual(self.level_with({'extra_verbose': 'False'}),
                         [logging.INFO, logging.WARNING])

    def test_the_default_changes_nothing(self):
        logging = user.airlink.logging
        self.assertEqual(self.level_with({}), [logging.DEBUG] * 2)

class TestAccumulatorExtractors(unittest.TestCase):
    """The accumulator must not fold the loop-injected AQI fields into
    archive records: WeeWX's default avg extractor would average the
    already-rounded AQI integers (a meaningless quantity).  The extension's
    own extractor computes them from the record's concentration instead, so
    that a station with columns for them stores what the xtype gives."""

    def setUp(self):
        self.orig_accum_maps = list(weewx.accum.accum_dict.maps)

    def tearDown(self):
        weewx.accum.accum_dict.maps[:] = self.orig_accum_maps

    def test_extractor_registered_for_full_aqi_family(self):
        AQI.register_accumulator_extractors()
        for obs_type in AQI.aqi_source_field:
            self.assertEqual(
                weewx.accum.accum_dict[obs_type]['extractor'], 'airlink_aqi')

    def test_aqi_fields_computed_from_the_records_concentration(self):
        AQI.register_accumulator_extractors()
        accum = weewx.accum.Accum(
            weeutil.weeutil.TimeSpan(1700000000, 1700000300))
        # Loop packets whose AQI toggles between 0 and 1: the default avg
        # extractor would put a bogus fractional AQI in the record.
        for i, (pm, aqi) in enumerate([(0.05, 0), (0.155, 1), (0.155, 1)]):
            accum.addRecord({
                'dateTime': 1700000100 + 5 * i,
                'usUnits': weewx.US,
                'pm2_5': pm,
                'pm2_5_aqi': aqi,
                'pm2_5_aqi_color': 128 * i,
            })
        record = accum.getRecord()
        # The concentration is extracted (averaged) as before...
        self.assertAlmostEqual(record['pm2_5'], (0.05 + 0.155 + 0.155) / 3)
        # ...and the AQI fields are those of that average.
        self.assertEqual(record['pm2_5_aqi'],
                         AQI.compute_pm2_5_aqi(record['pm2_5']))
        self.assertEqual(record['pm2_5_aqi_color'],
                         AQI.compute_pm2_5_aqi_color(record['pm2_5_aqi']))

    @staticmethod
    def accum_of(*concentrations):
        accum = weewx.accum.Accum(
            weeutil.weeutil.TimeSpan(1700000000, 1700000300))
        for i, pm in enumerate(concentrations):
            accum.addRecord({
                'dateTime': 1700000100 + 5 * i, 'usUnits': weewx.US,
                # The AQI first, so it is extracted before its source.
                'pm2_5_aqi_color': 0, 'pm2_5_aqi': 0,
                'pm2_5_nowcast_aqi': 0,
                'pm2_5': pm, 'pm2_5_nowcast': pm})
        return accum

    def test_a_hardware_record_is_given_the_aqi(self):
        """Under hardware record generation the accumulator adds to a
        record that came from the console, which has no pm2_5."""
        AQI.register_accumulator_extractors()
        record = {'dateTime': 1700000300, 'usUnits': weewx.US}
        self.accum_of(40.0, 60.0).augmentRecord(record)
        self.assertEqual(record['pm2_5'], 50.0)
        self.assertEqual(record['pm2_5_aqi'], AQI.compute_pm2_5_aqi(50.0))
        self.assertEqual(record['pm2_5_aqi_color'], (255 << 16) + (126 << 8))
        self.assertEqual(record['pm2_5_nowcast_aqi'],
                         AQI.compute_pm2_5_aqi(50.0))

    def test_no_usable_concentration_is_a_null_aqi(self):
        AQI.register_accumulator_extractors()
        record = self.accum_of(None, None).getRecord()
        self.assertIsNone(record['pm2_5_aqi'])
        self.assertIsNone(record['pm2_5_aqi_color'])

    def test_user_accumulator_config_takes_precedence(self):
        AQI.register_accumulator_extractors()
        # weewx.accum.initialize() loads the user's [Accumulator] section in
        # front of everything else; a user override must win over ours.
        weewx.accum.initialize(
            {'Accumulator': {'pm2_5_aqi': {'extractor': 'avg'}}})
        self.assertEqual(
            weewx.accum.accum_dict['pm2_5_aqi']['extractor'], 'avg')
        # Types the user didn't override still get ours.
        self.assertEqual(
            weewx.accum.accum_dict['pm2_5_1m_aqi']['extractor'],
            'airlink_aqi')

class TestGetScalar(unittest.TestCase):
    """Every registered AQI observation type resolves against the field it
    is computed from: pm2_5 (the database column) as well as the loop-only
    pm2_5_1m and pm2_5_nowcast."""

    def test_aqi_types_from_their_source_fields(self):
        record = {'dateTime': 1700000000, 'usUnits': weewx.US,
                  'pm2_5': 21.8, 'pm2_5_1m': 9.0, 'pm2_5_nowcast': 55.5}
        for obs_type, expected in [('pm2_5_aqi', 75),
                                   ('pm2_5_1m_aqi', 50),
                                   ('pm2_5_nowcast_aqi', 151)]:
            vt = AQI.get_scalar(obs_type, record)
            self.assertEqual(vt.value, expected, obs_type)
            self.assertEqual(vt.unit, 'aqi')
            self.assertEqual(vt.group, 'air_quality_index')

    def test_aqi_color_types_from_their_source_fields(self):
        record = {'dateTime': 1700000000, 'usUnits': weewx.US,
                  'pm2_5': 21.8, 'pm2_5_1m': 9.0, 'pm2_5_nowcast': 55.5}
        for obs_type, expected in [
                ('pm2_5_aqi_color', TestComputeAqiColor.YELLOW),
                ('pm2_5_1m_aqi_color', TestComputeAqiColor.GREEN),
                ('pm2_5_nowcast_aqi_color', TestComputeAqiColor.RED)]:
            vt = AQI.get_scalar(obs_type, record)
            self.assertEqual(vt.value, expected, obs_type)
            self.assertEqual(vt.unit, 'aqi_color')
            self.assertEqual(vt.group, 'air_quality_color')

    def test_unknown_type(self):
        with self.assertRaises(weewx.UnknownType):
            AQI.get_scalar('outTemp', {'pm2_5': 1.0})

    def test_no_record(self):
        with self.assertRaises(weewx.CannotCalculate):
            AQI.get_scalar('pm2_5_aqi', None)

    def test_record_without_source_field(self):
        # Archive records have no pm2_5_1m; the 1m/nowcast AQI types only
        # resolve against loop packets.
        record = {'dateTime': 1700000000, 'usUnits': weewx.US, 'pm2_5': 21.8}
        with self.assertRaises(weewx.UnknownType):
            AQI.get_scalar('pm2_5_1m_aqi', record)

    def test_record_with_null_pm2_5(self):
        # Catchup records inserted at startup have pm2_5 of None.
        with self.assertRaises(weewx.UnknownType):
            AQI.get_scalar('pm2_5_aqi',
                           {'dateTime': 1700000000, 'usUnits': weewx.US, 'pm2_5': None})

    def test_record_without_usunits(self):
        with self.assertRaises(weewx.CannotCalculate):
            AQI.get_scalar('pm2_5_aqi', {'dateTime': 1700000000, 'pm2_5': 21.8})

class TestGetSeries(unittest.TestCase):

    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.execute(
            "CREATE TABLE archive (dateTime INTEGER PRIMARY KEY, usUnits INTEGER, "
            "`interval` INTEGER, pm2_5 REAL)")
        self.db_manager = FakeDBManager(self.conn)

    def tearDown(self):
        self.conn.close()

    def test_unknown_type(self):
        # Loop-only AQI types cannot be charted from the database.
        for obs_type in ['outTemp', 'pm2_5_1m_aqi', 'pm2_5_nowcast_aqi']:
            with self.assertRaises(weewx.UnknownType):
                AQI.get_series(obs_type, weeutil.weeutil.TimeSpan(0, 4000),
                               self.db_manager)

    def test_series_without_aggregation(self):
        rows = [(3600, weewx.US, 5, 9.0), (3900, weewx.US, 5, 35.4)]
        self.conn.executemany("INSERT INTO archive VALUES (?, ?, ?, ?)", rows)
        start_vt, stop_vt, data_vt = AQI.get_series(
            'pm2_5_aqi', weeutil.weeutil.TimeSpan(0, 4000), self.db_manager)
        self.assertEqual(start_vt.value, [3300, 3600])
        self.assertEqual(stop_vt.value, [3600, 3900])
        self.assertEqual(data_vt.value, [50, 100])
        self.assertEqual(data_vt.unit, 'aqi')
        self.assertEqual(data_vt.group, 'air_quality_index')

    def test_series_of_colors(self):
        self.conn.execute("INSERT INTO archive VALUES (?, ?, ?, ?)",
                          (3600, weewx.US, 5, 55.5))
        _, _, data_vt = AQI.get_series(
            'pm2_5_aqi_color', weeutil.weeutil.TimeSpan(0, 4000), self.db_manager)
        self.assertEqual(data_vt.value, [TestComputeAqiColor.RED])

    def test_mixed_unit_systems_rejected(self):
        rows = [(3600, weewx.US, 5, 9.0), (3900, weewx.METRIC, 5, 35.4)]
        self.conn.executemany("INSERT INTO archive VALUES (?, ?, ?, ?)", rows)
        with self.assertRaises(weewx.UnsupportedFeature):
            AQI.get_series('pm2_5_aqi', weeutil.weeutil.TimeSpan(0, 4000), self.db_manager)

    def test_aggregation_delegates_to_archive_table(self):
        sentinel = object()
        with mock.patch.object(weewx.xtypes.ArchiveTable, 'get_series',
                               return_value=sentinel) as m:
            result = AQI.get_series('pm2_5_aqi', weeutil.weeutil.TimeSpan(0, 4000),
                                    self.db_manager, 'avg', 3600)
        self.assertIs(result, sentinel)
        m.assert_called_once()

class TestGetAggregate(unittest.TestCase):
    """Runs the xtype's aggregation SQL against a real (SQLite) database:
    an archive table and a pm2_5 daily summary table."""

    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.execute(
            "CREATE TABLE archive (dateTime INTEGER PRIMARY KEY, usUnits INTEGER, "
            "`interval` INTEGER, pm2_5 REAL)")
        self.conn.execute(
            "CREATE TABLE archive_day_pm2_5 (dateTime INTEGER PRIMARY KEY, "
            "min REAL, mintime INTEGER, max REAL, maxtime INTEGER, "
            "sum REAL, count INTEGER, wsum REAL, sumtime INTEGER)")
        self.db_manager = FakeDBManager(self.conn)

    def tearDown(self):
        self.conn.close()

    def insert_archive(self, rows):
        self.conn.executemany("INSERT INTO archive VALUES (?, ?, ?, ?)",
                              [(ts, weewx.US, 5, pm) for ts, pm in rows])

    def test_unknown_type(self):
        for obs_type in ['outTemp', 'pm2_5_1m_aqi', 'pm2_5_nowcast_aqi']:
            with self.assertRaises(weewx.UnknownType):
                AQI.get_aggregate(obs_type, weeutil.weeutil.TimeSpan(1000, 5000),
                                  'avg', self.db_manager)

    def test_unknown_aggregation(self):
        for agg in ['sum', 'not_a_thing']:
            with self.assertRaises(weewx.UnknownAggregation):
                AQI.get_aggregate('pm2_5_aqi', weeutil.weeutil.TimeSpan(1000, 5000),
                                  agg, self.db_manager)

    def test_archive_table_aggregates(self):
        # A span NOT on day boundaries: every aggregate must run against
        # the archive table.  (Before v2.0 the first/last SQL was
        # syntactically invalid; this test executes every statement.)
        self.insert_archive([(2000, 9.0), (3000, 35.4), (4000, 55.4)])
        span = weeutil.weeutil.TimeSpan(1000, 5000)
        expectations = {
            'first': 50,   # pm2_5 9.0
            'last': 150,   # pm2_5 55.4
            'min': 50,
            'max': 150,
            'avg': 96,     # pm2_5 (9.0 + 35.4 + 55.4) / 3 = 33.26
        }
        for agg, expected in expectations.items():
            vt = AQI.get_aggregate('pm2_5_aqi', span, agg, self.db_manager)
            self.assertEqual(vt.value, expected, 'aggregate %s' % agg)
            self.assertEqual(vt.unit, 'aqi')

    def test_a_leading_null_does_not_hide_the_days_aggregates(self):
        """A NULL pm2_5 at the START of the span -- what an outage across
        midnight leaves behind, the catch-up records WeeWX archives on restart
        for periods no proxy could fill -- stops none of the aggregates the
        sample report's tiles read.

        It does stop `$day.pm2_5_aqi.has_data`, and that is why the page
        gates on `$day.pm2_5.has_data` instead (pinned by
        TestSkinCategoryTable).  has_data resolves through the 'not_null'
        aggregate, which this xtype does not implement; WeeWX falls through
        to XTypeTable, whose record walk catches only CannotCalculate, while
        get_scalar raises UnknownType on a NULL pm2_5.  A leading NULL kills
        the walk before it reaches a good record; a NULL later in the day is
        harmless, because the walk has already returned True.  The second
        half of this test pins that raise -- if WeeWX or this xtype ever
        makes the walk survive a NULL, this test still passes and the gate
        simply stops mattering."""
        self.insert_archive([(2000, None), (3000, 9.0), (4000, 55.4)])
        span = weeutil.weeutil.TimeSpan(1000, 5000)
        for agg, expected in (('max', 150), ('min', 50), ('avg', 94),
                              ('first', 50), ('last', 150), ('count', 2)):
            vt = AQI.get_aggregate('pm2_5_aqi', span, agg, self.db_manager)
            self.assertEqual(vt.value, expected, 'aggregate %s' % agg)
        with self.assertRaises(weewx.UnknownType):
            AQI.get_scalar('pm2_5_aqi',
                           {'dateTime': 2000, 'usUnits': weewx.US, 'pm2_5': None})

    def test_count_is_not_aqi_transformed(self):
        # Regression: count used to be run through the AQI computation.
        self.insert_archive([(2000, 9.0), (3000, 35.4), (4000, 55.4)])
        vt = AQI.get_aggregate('pm2_5_aqi', weeutil.weeutil.TimeSpan(1000, 5000),
                               'count', self.db_manager)
        self.assertEqual(vt.value, 3)

    def test_color_aggregate(self):
        self.insert_archive([(2000, 9.0), (3000, 55.4)])
        vt = AQI.get_aggregate('pm2_5_aqi_color', weeutil.weeutil.TimeSpan(1000, 5000),
                               'max', self.db_manager)
        self.assertEqual(vt.value, TestComputeAqiColor.ORANGE)

    def test_empty_span(self):
        vt = AQI.get_aggregate('pm2_5_aqi', weeutil.weeutil.TimeSpan(6000, 7000),
                               'min', self.db_manager)
        self.assertIsNone(vt.value)

    @staticmethod
    def local_midnight(year, month, day):
        return int(time.mktime(
            datetime.datetime(year, month, day).timetuple()))

    def populate_day_summaries(self, with_archive=True):
        day1 = self.local_midnight(2026, 1, 5)
        day2 = self.local_midnight(2026, 1, 6)
        day3 = self.local_midnight(2026, 1, 7)
        # day1: avg 10, min 5, max 25.  day2: avg 30, min 15, max 35.
        self.conn.execute(
            "INSERT INTO archive_day_pm2_5 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (day1, 5.0, day1 + 60, 25.0, day1 + 120, 1000.0, 100, 1000.0, 100))
        self.conn.execute(
            "INSERT INTO archive_day_pm2_5 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (day2, 15.0, day2 + 60, 35.0, day2 + 120, 3000.0, 100, 3000.0, 100))
        if with_archive:
            # The day-boundary path reads usUnits from the archive table.
            self.insert_archive([(day1 + 300, 10.0)])
        return day1, day3

    def test_day_boundary_fast_path(self):
        day1, day3 = self.populate_day_summaries()
        span = weeutil.weeutil.TimeSpan(day1, day3)
        # Overall: avg (1000+3000)/(100+100) = 20, min 5, max 35.
        self.assertEqual(
            AQI.get_aggregate('pm2_5_aqi', span, 'avg', self.db_manager).value,
            AQI.compute_pm2_5_aqi(20.0))
        self.assertEqual(
            AQI.get_aggregate('pm2_5_aqi', span, 'min', self.db_manager).value,
            AQI.compute_pm2_5_aqi(5.0))
        self.assertEqual(
            AQI.get_aggregate('pm2_5_aqi', span, 'max', self.db_manager).value,
            AQI.compute_pm2_5_aqi(35.0))

    def test_day_boundary_with_empty_archive_table(self):
        # Day summaries but no archive rows: the usUnits lookup finds no
        # row.  The value still computes; the unit system is unknown.
        day1, day3 = self.populate_day_summaries(with_archive=False)
        vt = AQI.get_aggregate('pm2_5_aqi', weeutil.weeutil.TimeSpan(day1, day3),
                               'avg', self.db_manager)
        self.assertEqual(vt.value, AQI.compute_pm2_5_aqi(20.0))
        self.assertIsNone(vt.unit)

    def test_trailing_24h_window_uses_archive_table(self):
        # A span whose length is a multiple of 24 hours but which does NOT
        # start at midnight must not be routed to the daily summary table
        # (that would silently include data outside the span).
        day1, _ = self.populate_day_summaries()
        start = day1 + 3600
        stop = start + 24 * 3600
        self.insert_archive([(start + 300, 9.0), (start + 600, 35.4)])
        vt = AQI.get_aggregate('pm2_5_aqi', weeutil.weeutil.TimeSpan(start, stop),
                               'avg', self.db_manager)
        # Average of the archive rows within the span, (9.0 + 35.4) / 2 = 22.2;
        # the daily summaries (which would give 10.0) must not be consulted.
        self.assertEqual(vt.value, AQI.compute_pm2_5_aqi(22.2))

def archive_reading(pm_1_last=4, pm_2p5_last=9, pm_10_last=11, ts=None):
    """One airlink-proxy archive record: the AirLink's own shape, holding
    averages rather than a spot reading."""
    j = valid_response(ts)
    c = conditions(j)
    c['pm_1_last']   = pm_1_last
    c['pm_2p5_last'] = pm_2p5_last
    c['pm_10_last']  = pm_10_last
    return j

class TestAskProxy(unittest.TestCase):
    """The reachable/usable distinction: a proxy that answered is up, however
    little use its answer was.  Only silence takes it out of service."""

    def ask(self, response=None, side_effect=None, command='/get-version'):
        with mock.patch('user.airlink.requests.get',
                        return_value=response, side_effect=side_effect) as get:
            return user.airlink.ask_proxy(
                make_source('Proxy1', is_proxy=True), command), get

    def test_returns_parsed_json(self):
        a, get = self.ask(FakeResponse({'version': '2'}))
        self.assertEqual(a.value, {'version': '2'})
        self.assertTrue(a.reachable)
        self.assertEqual(get.call_args[1]['url'], 'http://host:8040/get-version')

    def test_an_error_envelope_is_no_value_but_still_reachable(self):
        # airlink-proxy answers 200 with this when its database is locked by
        # its own writer -- likeliest during a catchup burst.  Reading it as
        # "down" is what abandons the rest of the outage.
        body = {'data': None, 'error': {'code': 400, 'message': 'Unknown command: /bogus.'}}
        a, _ = self.ask(FakeResponse(body), command='/bogus')
        self.assertIsNone(a.value)
        self.assertTrue(a.reachable)

    def test_an_unparseable_body_is_still_reachable(self):
        a, _ = self.ask(FakeResponse(None, status_error=Exception('500')))
        self.assertIsNone(a.value)
        self.assertTrue(a.reachable)

    def test_null_error_member_is_a_result(self):
        a, _ = self.ask(FakeResponse(valid_response()),
                        command='/fetch-two-minute-record')
        self.assertIsNotNone(a.value)

    def test_silence_is_unreachable(self):
        a, _ = self.ask(side_effect=Exception('boom'))
        self.assertIsNone(a.value)
        self.assertFalse(a.reachable)

    def test_terminate_is_not_swallowed(self):
        with weewxd_running(), self.assertRaises(Terminate):
            self.ask(side_effect=Terminate('bye'))

class TestFetchProxyArchiveRecords(unittest.TestCase):

    def fetch(self, payload, since_ts=1000, max_ts=1300):
        with mock.patch('user.airlink.requests.get',
                        return_value=FakeResponse(payload)) as get:
            a = user.airlink.fetch_proxy_archive_records(
                make_source('Proxy1', is_proxy=True), since_ts, max_ts)
        return a.value, get

    def test_query_args_are_comma_separated(self):
        # The proxy splits on ',' -- an '&' would be parsed into since_ts.
        _, get = self.fetch([])
        self.assertEqual(
            get.call_args[1]['url'],
            'http://host:8040/fetch-archive-records?since_ts=1000,max_ts=1300')

    def test_records_are_parsed(self):
        records, _ = self.fetch([archive_reading(), archive_reading(pm_2p5_last=15)])
        self.assertEqual([r['pm2_5'] for r in records], [9, 15])

    def test_a_fractional_record_is_filled_in(self):
        records, _ = self.fetch([archive_reading(pm_2p5_last=9.25)])
        self.assertEqual([r['pm2_5'] for r in records], [9.25])

    def test_insane_records_are_skipped_not_fatal(self):
        bad = archive_reading()
        conditions(bad)['pm_2p5_last'] = 'nine'
        records, _ = self.fetch([bad, archive_reading()])
        self.assertEqual([r['pm2_5'] for r in records], [9])

    def test_type_5_records_are_converted(self):
        records, _ = self.fetch([type_5_response()])
        self.assertEqual(len(records), 1)
        self.assertIsNotNone(records[0]['pm_10_nowcast'])

    def test_not_a_list_returns_none(self):
        records, _ = self.fetch({'version': '2'})
        self.assertIsNone(records)

    def test_a_garbage_element_is_skipped_not_fatal(self):
        # Returning None here would be read by backfill_values as "proxy
        # unreachable", suppressing a proxy that answered.
        records, _ = self.fetch(['not a reading', archive_reading()])
        self.assertEqual([r['pm2_5'] for r in records], [9])

    def test_a_batch_of_only_garbage_is_empty_not_none(self):
        records, _ = self.fetch(['not a reading'])
        self.assertEqual(records, [])

    def test_unreachable_is_reported_as_such(self):
        with mock.patch('user.airlink.requests.get', side_effect=Exception('boom')):
            a = user.airlink.fetch_proxy_archive_records(
                make_source('Proxy1', is_proxy=True), 1000, 1300)
        self.assertIsNone(a.value)
        self.assertFalse(a.reachable)

    def test_a_useless_answer_is_not_reported_as_unreachable(self):
        with mock.patch('user.airlink.requests.get',
                        return_value=FakeResponse({'version': '2'})):
            a = user.airlink.fetch_proxy_archive_records(
                make_source('Proxy1', is_proxy=True), 1000, 1300)
        self.assertIsNone(a.value)
        self.assertTrue(a.reachable)

    def test_a_batch_that_cannot_be_walked_at_all_returns_none(self):
        # The per-reading handler catches a bad row; this is the backstop
        # around everything else, on a path where an escaping exception would
        # take weewxd down.
        class Unwalkable(list):
            def __iter__(self):
                raise ValueError('boom')
        records, _ = self.fetch(Unwalkable())
        self.assertIsNone(records)

    def test_empty_list_is_not_none(self):
        records, _ = self.fetch([])
        self.assertEqual(records, [])

class TestFetchProxyTwoMinuteRecord(unittest.TestCase):

    def fetch(self, payload):
        with mock.patch('user.airlink.requests.get', return_value=FakeResponse(payload)):
            return user.airlink.fetch_proxy_two_minute_record(
                make_source('Proxy1', is_proxy=True)).value

    def test_reading_is_parsed(self):
        self.assertEqual(self.fetch(archive_reading())['pm2_5'], 9)

    def test_no_reading_yet_is_an_error_envelope(self):
        # The proxy answers 'No two-minute average available.', not {}.
        self.assertIsNone(self.fetch(
            {'data': None, 'error': {'code': 400,
                                     'message': 'No two-minute average available.'}}))

    def test_not_an_object_returns_none(self):
        self.assertIsNone(self.fetch([]))

    def test_garbage_returns_none(self):
        self.assertIsNone(self.fetch({'data': 'nonsense'}))

    def test_null_data_returns_none(self):
        self.assertIsNone(self.fetch({'data': None, 'error': None}))

    def test_unreachable_returns_none(self):
        with mock.patch('user.airlink.requests.get', side_effect=Exception('boom')):
            a = user.airlink.fetch_proxy_two_minute_record(
                make_source('Proxy1', is_proxy=True))
        self.assertIsNone(a.value)
        self.assertFalse(a.reachable)

class TestAveragePmValues(unittest.TestCase):

    def test_averages_each_observation(self):
        values = user.airlink.average_pm_values(
            [{'pm1_0': 2, 'pm2_5': 10, 'pm10_0': 20},
             {'pm1_0': 4, 'pm2_5': 20, 'pm10_0': 30}])
        self.assertEqual(values, {'pm1_0': 3.0, 'pm2_5': 15.0, 'pm10_0': 25.0})

    def test_a_field_is_averaged_over_the_records_that_reported_it(self):
        values = user.airlink.average_pm_values(
            [{'pm1_0': 2, 'pm2_5': 10, 'pm10_0': None},
             {'pm1_0': 4, 'pm2_5': None, 'pm10_0': None}])
        self.assertEqual(values, {'pm1_0': 3.0, 'pm2_5': 10.0})

    def test_no_records_is_no_values(self):
        self.assertEqual(user.airlink.average_pm_values([]), {})

class TestProxySupportsCatchup(unittest.TestCase):

    def ask(self, answers, archive_interval=300):
        """answers: a dict of command suffix -> payload (or an Exception)."""
        def fake_get(url, timeout):
            for suffix, payload in answers.items():
                if url.endswith(suffix):
                    if isinstance(payload, Exception):
                        raise payload
                    return FakeResponse(payload)
            raise AssertionError('unexpected url: %s' % url)
        with mock.patch('user.airlink.requests.get',
                        side_effect=lambda url, timeout: fake_get(url, timeout)):
            return user.airlink.proxy_supports_catchup(
                make_source('Proxy1', is_proxy=True), archive_interval).value

    def test_matching_version_and_interval(self):
        self.assertTrue(self.ask({'/get-version': {'version': '2'},
                                  '/get-archive-interval-secs': {'archive-interval-secs': 300}}))

    def test_old_api_version_is_refused(self):
        # Version 1 files the single boundary poll, not an average.
        self.assertFalse(self.ask({'/get-version': {'version': '1'}}))

    def test_a_later_api_version_is_accepted(self):
        # A command set only grows.  Refusing a later one would silently
        # disable catch-up until every user restarted weewxd, since the
        # refusal is remembered for the life of the process.
        self.assertTrue(self.ask({'/get-version': {'version': '3'},
                                  '/get-archive-interval-secs': {'archive-interval-secs': 300}}))

    def test_a_version_that_is_not_a_number_is_refused(self):
        self.assertFalse(self.ask({'/get-version': {'version': 'two'}}))

    def test_a_dotted_version_is_not_mistaken_for_an_old_one(self):
        # int('2.1') raises, which would land in the refused branch and claim
        # the proxy speaks something older than 2 -- remembered for the life
        # of the process.
        for version in ('2.1', '3.0'):
            self.assertTrue(
                self.ask({'/get-version': {'version': version},
                          '/get-archive-interval-secs': {'archive-interval-secs': 300}}),
                version)
        self.assertFalse(self.ask({'/get-version': {'version': '1.9'}}))

    def test_missing_version_is_refused(self):
        self.assertFalse(self.ask({'/get-version': {}}))

    def test_a_shorter_interval_that_divides_evenly_is_accepted(self):
        # Five of the proxy's 60 second records cover one 300 second WeeWX
        # period, and are averaged together.
        self.assertTrue(self.ask({'/get-version': {'version': '2'},
                                  '/get-archive-interval-secs': {'archive-interval-secs': 60}}))

    def test_an_interval_that_does_not_divide_is_refused(self):
        self.assertFalse(self.ask({'/get-version': {'version': '2'},
                                   '/get-archive-interval-secs': {'archive-interval-secs': 400}}))

    def test_a_longer_interval_is_refused(self):
        # A WeeWX period can fall entirely inside one of the proxy's records.
        self.assertFalse(self.ask({'/get-version': {'version': '2'},
                                   '/get-archive-interval-secs': {'archive-interval-secs': 600}}))

    def test_a_zero_interval_is_refused(self):
        self.assertFalse(self.ask({'/get-version': {'version': '2'},
                                   '/get-archive-interval-secs': {'archive-interval-secs': 0}}))

    def test_missing_interval_is_refused(self):
        self.assertFalse(self.ask({'/get-version': {'version': '2'},
                                   '/get-archive-interval-secs': {}}))

    def test_interval_as_a_string_still_matches(self):
        self.assertTrue(self.ask({'/get-version': {'version': '2'},
                                  '/get-archive-interval-secs': {'archive-interval-secs': '300'}}))

    def test_unreachable_leaves_the_question_open(self):
        self.assertIsNone(self.ask({'/get-version': Exception('down')}))

    def test_unreachable_on_the_interval_leaves_it_open(self):
        self.assertIsNone(self.ask({'/get-version': {'version': '2'},
                                    '/get-archive-interval-secs': Exception('down')}))

class TestRecordInjections(unittest.TestCase):

    def test_only_what_was_inserted_is_tallied(self):
        cfg = make_cfg()
        AirLink.record_injections(cfg, {'dateTime': 1000, 'pm2_5': 9})
        self.assertEqual(cfg.injections['pm2_5'], [1000.0])
        self.assertEqual(cfg.injections['pm1_0'], [])

    def test_retention_follows_the_interval_catchup_measures_with(self):
        # Under hardware record generation the console's interval can exceed
        # weewx.conf's.  Pruning to the shorter one would make a period WeeWX
        # watched look unwatched, and its real average would be overwritten.
        cfg = make_cfg(archive_interval=300)
        cfg.injection_retention_secs = 2 * 1800
        AirLink.record_injections(cfg, {'dateTime': 1000, 'pm2_5': 9})
        AirLink.record_injections(cfg, {'dateTime': 1000 + 601, 'pm2_5': 9})
        # Still inside 3600s of retention, where 2 * 300 would have dropped it.
        self.assertEqual(cfg.injections['pm2_5'], [1000.0, 1601.0])

    def test_retention_falls_back_to_the_archive_interval(self):
        # What the __main__ harness gets: nothing sets the field.
        cfg = make_cfg(archive_interval=300)
        self.assertIsNone(cfg.injection_retention_secs)
        AirLink.record_injections(cfg, {'dateTime': 1000, 'pm2_5': 9})
        AirLink.record_injections(cfg, {'dateTime': 1000 + 601, 'pm2_5': 9})
        self.assertEqual(cfg.injections['pm2_5'], [1601.0])

    def test_old_entries_are_pruned(self):
        cfg = make_cfg(archive_interval=300)
        AirLink.record_injections(cfg, {'dateTime': 1000, 'pm2_5': 9})
        # Two archive intervals later, the first entry is gone.
        AirLink.record_injections(cfg, {'dateTime': 1000 + 601, 'pm2_5': 9})
        self.assertEqual(cfg.injections['pm2_5'], [1601.0])

class AirLinkServiceTestCase(unittest.TestCase):
    """Builds real AirLink services, restoring the global xtype and
    accumulator registries afterwards."""

    def setUp(self):
        self._xtypes = list(weewx.xtypes.xtypes)
        self._accum_maps = list(weewx.accum.accum_dict.maps)

    def tearDown(self):
        weewx.xtypes.xtypes[:] = self._xtypes
        weewx.accum.accum_dict.maps[:] = self._accum_maps

    def make_airlink(self, proxy=True, archive_interval=300,
                     record_generation='software', concentrations=None,
                     console_interval=300):
        engine = mock.Mock()
        engine.console.archive_interval = console_interval
        airlink_dict = {}
        if proxy:
            airlink_dict['Proxy1'] = {'enable': True, 'hostname': 'p1'}
        airlink_dict['Sensor1'] = {'enable': True, 'hostname': 's1'}
        config = {
            'AirLink': airlink_dict,
            'StdArchive': {'archive_interval': archive_interval,
                           'record_generation': record_generation},
        }
        with mock.patch('user.airlink.get_concentrations', return_value=concentrations), \
             mock.patch('user.airlink.threading.Thread'):
            return AirLink(engine, config)

class TestArchiveRecordBinding(AirLinkServiceTestCase):

    def test_bound_when_a_proxy_is_configured(self):
        a = self.make_airlink(proxy=True)
        self.assertIn(mock.call(weewx.NEW_ARCHIVE_RECORD, a.new_archive_record),
                      a.engine.bind.call_args_list)

    def test_not_bound_without_a_proxy(self):
        # An AirLink queried directly keeps no history, so there is nothing to
        # ask and the handler is never bound.
        a = self.make_airlink(proxy=False)
        self.assertEqual([c[0][0] for c in a.engine.bind.call_args_list],
                         [weewx.NEW_LOOP_PACKET])

    def test_software_generation_uses_the_configured_interval(self):
        a = self.make_airlink(archive_interval=300, record_generation='software',
                              console_interval=60)
        self.assertEqual(a.archive_interval, 300)

    def test_hardware_generation_uses_the_console_interval(self):
        a = self.make_airlink(archive_interval=300, record_generation='hardware',
                              console_interval=60)
        self.assertEqual(a.archive_interval, 60)

    def test_a_console_that_answers_none_falls_back(self):
        a = self.make_airlink(archive_interval=300, record_generation='hardware',
                              console_interval=None)
        self.assertEqual(a.archive_interval, 300)

    def test_a_console_that_cannot_answer_falls_back(self):
        engine = mock.Mock()
        type(engine.console).archive_interval = mock.PropertyMock(
            side_effect=NotImplementedError)
        config = {
            'AirLink': {'Proxy1': {'enable': True, 'hostname': 'p1'}},
            'StdArchive': {'archive_interval': 300, 'record_generation': 'hardware'},
        }
        with mock.patch('user.airlink.get_concentrations', return_value=None), \
             mock.patch('user.airlink.threading.Thread'):
            a = AirLink(engine, config)
        self.assertEqual(a.archive_interval, 300)

    def test_injection_retention_follows_the_catchup_interval(self):
        # The tally must reach back at least as far as the period
        # new_archive_record measures, which under hardware generation is the
        # console's interval, not weewx.conf's.
        a = self.make_airlink(archive_interval=300, record_generation='hardware',
                              console_interval=1800)
        self.assertEqual(a.archive_interval, 1800)
        self.assertEqual(a.cfg.injection_retention_secs, 3600)

    def test_freshness_interval_is_left_alone(self):
        # cfg.archive_interval decides how long a reading stays fresh and must
        # keep answering from weewx.conf exactly as it always has.
        a = self.make_airlink(archive_interval=300, record_generation='hardware',
                              console_interval=60)
        self.assertEqual(a.cfg.archive_interval, 300)

class TestNewArchiveRecord(AirLinkServiceTestCase):

    @staticmethod
    def event(record):
        return type('Event', (), {'record': record})()

    def test_fills_a_period_the_extension_missed(self):
        a = self.make_airlink()
        record = {'dateTime': 2000, 'interval': 5}
        with mock.patch.object(a, 'backfill_values',
                               return_value={'pm1_0': 1.0, 'pm2_5': 9.0, 'pm10_0': 11.0}) as bf:
            a.new_archive_record(self.event(record))
        self.assertEqual(record['pm2_5'], 9.0)
        # The span is the record's own interval, in seconds.
        bf.assert_called_once_with(1700, 2000)

    def test_a_fractional_interval_is_not_truncated(self):
        # Under software record generation WeeWX sets interval by true
        # division, so a 90 second archive interval arrives as 1.5.
        # Truncating it would ask the proxy for a 60 second window and put
        # start_ts 30 seconds inside the period.
        a = self.make_airlink(archive_interval=90)
        with mock.patch.object(a, 'backfill_values', return_value={}) as bf:
            a.new_archive_record(self.event({'dateTime': 2000, 'interval': 1.5}))
        bf.assert_called_once_with(1910, 2000)

    def test_a_record_with_no_timestamp_is_left_alone(self):
        # Arithmetic on a null dateTime would raise ahead of the guarded
        # call, on the main thread.  A record that cannot say which period it
        # covers cannot be filled in either.
        a = self.make_airlink()
        record = {'dateTime': None, 'interval': 5}
        with mock.patch.object(a, 'backfill_values') as bf:
            a.new_archive_record(self.event(record))
        bf.assert_not_called()
        self.assertNotIn('pm2_5', record)

    def test_a_null_interval_does_not_take_weewxd_down(self):
        # A record read back with a NULL interval used to raise TypeError
        # outside the guarded call.
        a = self.make_airlink(archive_interval=300)
        with mock.patch.object(a, 'backfill_values', return_value={}) as bf:
            a.new_archive_record(self.event({'dateTime': 2000, 'interval': None}))
        bf.assert_called_once_with(1700, 2000)

    def test_the_configured_interval_is_used_when_the_record_has_none(self):
        a = self.make_airlink(archive_interval=300)
        with mock.patch.object(a, 'backfill_values', return_value={}) as bf:
            a.new_archive_record(self.event({'dateTime': 2000}))
        bf.assert_called_once_with(1700, 2000)

    def test_a_record_that_already_has_values_is_left_alone(self):
        a = self.make_airlink()
        record = {'dateTime': 2000, 'interval': 5,
                  'pm1_0': 1.0, 'pm2_5': 9.0, 'pm10_0': 11.0}
        with mock.patch.object(a, 'backfill_values') as bf:
            a.new_archive_record(self.event(record))
        bf.assert_not_called()

    def test_a_period_the_extension_injected_into_is_left_alone(self):
        a = self.make_airlink()
        # A loop packet inside the period got pm data, so the accumulator has
        # the period's samples even though the record does not show them yet.
        with a.cfg.lock:
            AirLink.record_injections(a.cfg, {'dateTime': 1900, 'pm1_0': 1,
                                              'pm2_5': 9, 'pm10_0': 11})
        with mock.patch.object(a, 'backfill_values') as bf:
            a.new_archive_record(self.event({'dateTime': 2000, 'interval': 5}))
        bf.assert_not_called()

    def test_an_injection_outside_the_period_does_not_count(self):
        a = self.make_airlink()
        with a.cfg.lock:
            AirLink.record_injections(a.cfg, {'dateTime': 1700, 'pm2_5': 9})
        # start_ts is exclusive: 1700 is the previous period's.
        with mock.patch.object(a, 'backfill_values', return_value={}) as bf:
            a.new_archive_record(self.event({'dateTime': 2000, 'interval': 5}))
        bf.assert_called_once()

    def test_a_none_value_is_treated_as_missing(self):
        # Under software record generation the accumulator writes None for a
        # type it holds with no usable values.
        a = self.make_airlink()
        record = {'dateTime': 2000, 'interval': 5, 'pm2_5': None}
        with mock.patch.object(a, 'backfill_values', return_value={'pm2_5': 9.0}):
            a.new_archive_record(self.event(record))
        self.assertEqual(record['pm2_5'], 9.0)

    def test_the_nothing_to_fill_message_is_logged_once(self):
        # A catchup burst dispatches every record of an outage back to back.
        a = self.make_airlink()
        with mock.patch.object(a, 'backfill_values', return_value={}):
            with self.assertLogs('user.airlink', level='INFO') as first:
                a.new_archive_record(self.event({'dateTime': 2000, 'interval': 5}))
            self.assertTrue(any('No airlink-proxy data' in m for m in first.output))
            self.assertTrue(a.no_data_logged)
            # The next record in the burst says it at debug, not info.
            with self.assertLogs('user.airlink', level='DEBUG') as again:
                a.new_archive_record(self.event({'dateTime': 2300, 'interval': 5}))
            self.assertFalse(any(m.startswith('INFO') and 'No airlink-proxy data' in m
                                 for m in again.output))

    def test_a_successful_fill_rearms_the_message(self):
        a = self.make_airlink()
        with mock.patch.object(a, 'backfill_values', return_value={}):
            a.new_archive_record(self.event({'dateTime': 2000, 'interval': 5}))
        self.assertTrue(a.no_data_logged)
        with mock.patch.object(a, 'backfill_values', return_value={'pm2_5': 9.0}):
            a.new_archive_record(self.event({'dateTime': 2300, 'interval': 5}))
        self.assertFalse(a.no_data_logged)

    def test_nothing_to_fill_with_leaves_the_record_untouched(self):
        a = self.make_airlink()
        record = {'dateTime': 2000, 'interval': 5}
        with mock.patch.object(a, 'backfill_values', return_value={}):
            a.new_archive_record(self.event(record))
        self.assertNotIn('pm2_5', record)

    def test_an_exception_does_not_reach_weewx(self):
        a = self.make_airlink()
        record = {'dateTime': 2000, 'interval': 5}
        with mock.patch.object(a, 'backfill_values', side_effect=Exception('boom')):
            a.new_archive_record(self.event(record))
        self.assertNotIn('pm2_5', record)

    def test_terminate_is_not_swallowed(self):
        a = self.make_airlink()
        with mock.patch.object(a, 'backfill_values', side_effect=Terminate('bye')):
            with weewxd_running(), self.assertRaises(Terminate):
                a.new_archive_record(self.event({'dateTime': 2000, 'interval': 5}))

class TestBackfillValues(AirLinkServiceTestCase):

    def test_archive_records_are_averaged(self):
        a = self.make_airlink()
        with mock.patch.object(a, 'usable_proxies', return_value=a.cfg.sources[:1]), \
             mock.patch('user.airlink.fetch_proxy_archive_records',
                        return_value=answer([{'pm2_5': 10}, {'pm2_5': 20}])):
            values = a.backfill_values(1700, 2000)
        self.assertEqual(values, {'pm2_5': 15.0})

    def test_an_unreachable_proxy_is_not_asked_again_this_interval(self):
        a = self.make_airlink()
        with mock.patch.object(a, 'usable_proxies', return_value=a.cfg.sources[:1]), \
             mock.patch('user.airlink.fetch_proxy_archive_records',
                        return_value=answer(reachable=False)):
            a.backfill_values(1700, int(time.time()) - 3600)
        self.assertTrue(a.proxy_retry_after['p1:8040'] > time.time())

    def test_a_proxy_that_answered_badly_is_not_taken_out_of_service(self):
        # airlink-proxy answers 200 with an error envelope when its own
        # writer holds the database lock -- likeliest during a catchup burst,
        # when we fire a query per record.  Suppressing on that would skip
        # every remaining period of the outage, permanently, from a proxy
        # that is up and holds the data.
        a = self.make_airlink()
        with mock.patch.object(a, 'usable_proxies', return_value=a.cfg.sources[:1]), \
             mock.patch('user.airlink.fetch_proxy_archive_records',
                        return_value=answer(reachable=True)), \
             mock.patch('user.airlink.fetch_proxy_two_minute_record',
                        return_value=answer()):
            a.backfill_values(1700, int(time.time()) - 3600)
        self.assertNotIn('p1:8040', a.proxy_retry_after)

    def test_a_proxy_that_answered_badly_is_still_asked_for_two_minutes(self):
        a = self.make_airlink()
        end_ts = int(time.time()) - 10
        with mock.patch.object(a, 'usable_proxies', return_value=a.cfg.sources[:1]), \
             mock.patch('user.airlink.fetch_proxy_archive_records',
                        return_value=answer(reachable=True)), \
             mock.patch('user.airlink.fetch_proxy_two_minute_record',
                        return_value=answer({'dateTime': time.time() - 5,
                                             'pm2_5': 12})) as two_min:
            values = a.backfill_values(end_ts - 300, end_ts)
        two_min.assert_called_once()
        self.assertEqual(values, {'pm2_5': 12.0})

    def test_an_old_period_with_no_records_stays_empty(self):
        # Nothing in hand describes a period that closed hours ago.  An empty
        # column is the right answer.
        a = self.make_airlink(concentrations=fresh_concentrations())
        with mock.patch.object(a, 'usable_proxies', return_value=a.cfg.sources[:1]), \
             mock.patch('user.airlink.fetch_proxy_archive_records', return_value=answer([])):
            values = a.backfill_values(1700, int(time.time()) - 3600)
        self.assertEqual(values, {})

    def test_the_two_minute_average_fills_the_period_just_closed(self):
        a = self.make_airlink()
        end_ts = int(time.time()) - 10
        with mock.patch.object(a, 'usable_proxies', return_value=a.cfg.sources[:1]), \
             mock.patch('user.airlink.fetch_proxy_archive_records', return_value=answer([])), \
             mock.patch('user.airlink.fetch_proxy_two_minute_record',
                        return_value=answer({'dateTime': time.time() - 5, 'pm2_5': 12})):
            values = a.backfill_values(end_ts - 300, end_ts)
        self.assertEqual(values, {'pm2_5': 12.0})

    def test_a_two_minute_average_whose_window_misses_the_period_is_refused(self):
        # Its window is [reading_ts - 120, reading_ts]; dated before the
        # period's start, it cannot reach into the period.
        a = self.make_airlink()
        end_ts = int(time.time()) - 10
        start_ts = end_ts - 300
        with mock.patch.object(a, 'usable_proxies', return_value=a.cfg.sources[:1]), \
             mock.patch('user.airlink.fetch_proxy_archive_records', return_value=answer([])), \
             mock.patch('user.airlink.fetch_proxy_two_minute_record',
                        return_value=answer({'dateTime': start_ts, 'pm2_5': 12})):
            values = a.backfill_values(start_ts, end_ts)
        self.assertEqual(values, {})

    def test_a_stale_two_minute_average_is_refused(self):
        # A proxy keeps serving its last two minute average after the AirLink
        # dies -- the row is replaced, never cleared.  Using it would freeze
        # that value into every archive record from then on.
        a = self.make_airlink()
        end_ts = int(time.time()) - 10
        with mock.patch.object(a, 'usable_proxies', return_value=a.cfg.sources[:1]), \
             mock.patch('user.airlink.fetch_proxy_archive_records', return_value=answer([])), \
             mock.patch('user.airlink.fetch_proxy_two_minute_record',
                        return_value=answer({'dateTime': time.time() - 3600, 'pm2_5': 12})):
            values = a.backfill_values(end_ts - 300, end_ts)
        self.assertEqual(values, {})

    def test_a_two_minute_average_of_unknown_age_is_refused(self):
        # last_report_time is allowed to be null, so dateTime can be None.
        a = self.make_airlink()
        end_ts = int(time.time()) - 10
        with mock.patch.object(a, 'usable_proxies', return_value=a.cfg.sources[:1]), \
             mock.patch('user.airlink.fetch_proxy_archive_records', return_value=answer([])), \
             mock.patch('user.airlink.fetch_proxy_two_minute_record',
                        return_value=answer({'dateTime': None, 'pm2_5': 12})):
            values = a.backfill_values(end_ts - 300, end_ts)
        self.assertEqual(values, {})

    def test_archive_records_with_no_usable_values_fall_through(self):
        # Sane records, but the pm sensor reported nothing: keep looking
        # rather than treating {} as the answer.
        a = self.make_airlink()
        end_ts = int(time.time()) - 10
        with mock.patch.object(a, 'usable_proxies', return_value=a.cfg.sources[:1]), \
             mock.patch('user.airlink.fetch_proxy_archive_records',
                        return_value=answer([{'pm1_0': None, 'pm2_5': None, 'pm10_0': None}])), \
             mock.patch('user.airlink.fetch_proxy_two_minute_record',
                        return_value=answer({'dateTime': time.time() - 5, 'pm2_5': 12})):
            values = a.backfill_values(end_ts - 300, end_ts)
        self.assertEqual(values, {'pm2_5': 12.0})

    def test_an_unreachable_proxy_is_not_asked_for_its_two_minute_average(self):
        # It has already cost one timeout on the main thread.
        a = self.make_airlink()
        end_ts = int(time.time()) - 10
        with mock.patch.object(a, 'usable_proxies', return_value=a.cfg.sources[:1]), \
             mock.patch('user.airlink.fetch_proxy_archive_records',
                        return_value=answer(reachable=False)), \
             mock.patch('user.airlink.fetch_proxy_two_minute_record') as two_min:
            a.backfill_values(end_ts - 300, end_ts)
        two_min.assert_not_called()

    def in_hand(self, timestamp):
        """backfill_values for a period ending 10s ago, with the reading in
        hand taken at `timestamp` and both proxy paths empty."""
        conc = fresh_concentrations(timestamp=timestamp)
        a = self.make_airlink(concentrations=conc)
        with a.cfg.lock:
            a.cfg.concentrations = conc
        end_ts = int(time.time()) - 10
        with mock.patch.object(a, 'usable_proxies', return_value=a.cfg.sources[:1]), \
             mock.patch('user.airlink.fetch_proxy_archive_records', return_value=answer([])), \
             mock.patch('user.airlink.fetch_proxy_two_minute_record', return_value=answer()):
            return a.backfill_values(end_ts - 300, end_ts), conc, end_ts

    def test_a_reading_taken_inside_the_period_is_the_last_resort(self):
        # A spot reading has no duration, so it overlaps the period only by
        # being taken inside it.
        values, conc, _ = self.in_hand(int(time.time()) - 100)
        self.assertEqual(values['pm2_5'], conc.pm_2p5_last)

    def test_an_old_period_can_still_use_a_reading_taken_inside_it(self):
        # The two minute window governs the proxy's two minute average, not
        # the reading in hand -- whose rule is simply that it was taken
        # inside the period.  A period that closed an hour ago can still hold
        # a qualifying sample.
        conc = fresh_concentrations(timestamp=time.time() - 3700)
        a = self.make_airlink(concentrations=conc)
        with a.cfg.lock:
            a.cfg.concentrations = conc
        end_ts = int(time.time()) - 3600
        with mock.patch.object(a, 'usable_proxies', return_value=a.cfg.sources[:1]), \
             mock.patch('user.airlink.fetch_proxy_archive_records', return_value=answer([])), \
             mock.patch('user.airlink.fetch_proxy_two_minute_record') as two_min:
            values = a.backfill_values(end_ts - 300, end_ts)
        # ...and the two minute average is not even asked for, since its own
        # window cannot reach that far back.
        two_min.assert_not_called()
        self.assertEqual(values['pm2_5'], conc.pm_2p5_last)

    def test_a_reading_taken_after_the_period_is_refused(self):
        # The realistic case at startup: the first fetch runs after the last
        # catch-up period has already closed.  However recent it is, it
        # describes a moment the period does not contain.
        values, _, _ = self.in_hand(time.time())
        self.assertEqual(values, {})

    def test_a_reading_taken_before_the_period_is_refused(self):
        # Older than the period's start: it predates the window entirely.
        values, _, _ = self.in_hand(int(time.time()) - 410)
        self.assertEqual(values, {})

    def test_a_stale_reading_in_hand_is_not_used(self):
        conc = fresh_concentrations(timestamp=time.time() - 3600)
        a = self.make_airlink(concentrations=conc)
        with a.cfg.lock:
            a.cfg.concentrations = conc
        end_ts = int(time.time()) - 10
        with mock.patch.object(a, 'usable_proxies', return_value=a.cfg.sources[:1]), \
             mock.patch('user.airlink.fetch_proxy_archive_records', return_value=answer([])), \
             mock.patch('user.airlink.fetch_proxy_two_minute_record', return_value=answer()):
            values = a.backfill_values(end_ts - 300, end_ts)
        self.assertEqual(values, {})

    def test_a_two_minute_record_with_no_pm_values_is_passed_over(self):
        a = self.make_airlink()
        end_ts = int(time.time()) - 10
        with mock.patch.object(a, 'usable_proxies', return_value=a.cfg.sources[:1]), \
             mock.patch('user.airlink.fetch_proxy_archive_records', return_value=answer([])), \
             mock.patch('user.airlink.fetch_proxy_two_minute_record',
                        return_value=answer({'dateTime': time.time() - 5, 'pm1_0': None,
                                             'pm2_5': None, 'pm10_0': None})):
            values = a.backfill_values(end_ts - 300, end_ts)
        self.assertEqual(values, {})

    def test_no_reading_at_all_is_no_values(self):
        a = self.make_airlink()
        end_ts = int(time.time()) - 10
        with mock.patch.object(a, 'usable_proxies', return_value=a.cfg.sources[:1]), \
             mock.patch('user.airlink.fetch_proxy_archive_records', return_value=answer([])), \
             mock.patch('user.airlink.fetch_proxy_two_minute_record', return_value=answer()):
            values = a.backfill_values(end_ts - 300, end_ts)
        self.assertEqual(values, {})

class TestUsableProxies(AirLinkServiceTestCase):

    def test_the_answer_is_asked_once_and_remembered(self):
        a = self.make_airlink()
        with mock.patch('user.airlink.proxy_supports_catchup', return_value=answer(True)) as ask:
            self.assertEqual(len(a.usable_proxies()), 1)
            self.assertEqual(len(a.usable_proxies()), 1)
        ask.assert_called_once()

    def test_a_refused_proxy_is_never_used(self):
        a = self.make_airlink()
        with mock.patch('user.airlink.proxy_supports_catchup', return_value=answer(False)) as ask:
            self.assertEqual(a.usable_proxies(), [])
            self.assertEqual(a.usable_proxies(), [])
        ask.assert_called_once()

    def test_an_unreachable_proxy_is_asked_again_later(self):
        a = self.make_airlink()
        with mock.patch('user.airlink.proxy_supports_catchup',
                        return_value=answer(reachable=False)):
            self.assertEqual(a.usable_proxies(), [])
        self.assertTrue(a.proxy_retry_after['p1:8040'] > time.time())
        # Within the backoff window it is not even asked.
        with mock.patch('user.airlink.proxy_supports_catchup') as ask:
            self.assertEqual(a.usable_proxies(), [])
        ask.assert_not_called()

    def test_an_undecided_but_reachable_proxy_is_not_suppressed(self):
        # It answered; it just did not say enough to decide.  Asking again
        # next period costs nothing it has not already paid.
        a = self.make_airlink()
        with mock.patch('user.airlink.proxy_supports_catchup',
                        return_value=answer(reachable=True)) as ask:
            self.assertEqual(a.usable_proxies(), [])
            self.assertNotIn('p1:8040', a.proxy_retry_after)
            self.assertEqual(a.usable_proxies(), [])
        self.assertEqual(ask.call_count, 2)

    def test_sensors_are_never_asked(self):
        a = self.make_airlink(proxy=False)
        with mock.patch('user.airlink.proxy_supports_catchup') as ask:
            self.assertEqual(a.usable_proxies(), [])
        ask.assert_not_called()

def load_install_module(name):
    """install.py, loaded as a module.

    Compiled straight from the source text rather than loaded through
    importlib's file loader: that loader caches bytecode under
    __pycache__ and reuses it whenever the file's SIZE and its mtime
    SECOND both match, so two same-length edits inside one second leave
    these guards reading the PREVIOUS install.py.  That is not
    hypothetical -- it happened while proving the guards below fail when
    sabotaged, and it made a sabotaged stanza test green.

    Importing weecfg.extension first mirrors what weectl does before it
    loads an installer; install.py imports ExtensionInstaller from there,
    its home since 2015."""
    importlib.import_module('weecfg.extension')
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        'install.py')
    with open(path, encoding='utf-8') as f:
        source = f.read()
    module = types.ModuleType(name)
    module.__file__ = path
    exec(compile(source, path, 'exec'), module.__dict__)
    return module

class TestInstallerConfig(unittest.TestCase):
    """install.py's [StdReport] and [AirLink] defaults.  These are only ever
    read on a fresh `weectl extension install`, so a wrong value ships
    silently: weecfg merges the stanza with conditional_merge, which fills in
    absent keys only and never rewrites an existing weewx.conf."""

    REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    @classmethod
    def install_module(cls):
        """install.py, loaded rather than scraped: the stanza is built by
        running the file, since the CONFIG text is parsed by ConfigObj at
        import."""
        return load_install_module('airlink_install')

    @classmethod
    def installer_config(cls):
        """install.py's config stanza, whichever form it is written in."""
        return cls.install_module().AirLinkInstaller()['config']

    def test_html_root_is_a_bare_subdirectory(self):
        """HTML_ROOT must NOT carry a public_html prefix.  weecfg prepends the
        installation's own StdReport HTML_ROOT at install time
        (ExtensionEngine.install_config -> prepend_path), so 'airlink' becomes
        public_html/airlink -- or whatever that installation uses.  Writing
        'public_html/airlink' here would land the report in
        public_html/public_html/airlink."""
        report = self.installer_config()['StdReport']['AirLinkReport']
        self.assertEqual(report['HTML_ROOT'], 'airlink')
        self.assertEqual(report['skin'], 'airlink')

    def test_demo_report_is_enabled_by_default(self):
        # The sample report is meant to render without the user turning it on.
        report = self.installer_config()['StdReport']['AirLinkReport']
        self.assertTrue(weeutil.weeutil.to_bool(report['enable']))

    SOURCE_SECTIONS = ['Proxy1', 'Proxy2', 'Sensor1', 'Sensor2']

    # A commented-out assignment: '#timeout = 1', never a prose comment,
    # which always has a space after the '#'.
    COMMENTED_OPTION_RE = re.compile(r'^(\s*)#(\w+)\s*=\s*(.+?)\s*$')
    SECTION_RE = re.compile(r'^\s*(\[+)([^\]]+)\]+\s*$')

    @classmethod
    def commented_options(cls):
        """install.py's commented-out assignments, as {section: {option:
        value}} -- the source section's own name for each.  Read out of
        CONFIG as text because a commented-out option is by definition
        absent from the parsed object."""
        found = {}
        section = None
        for line in cls.install_module().CONFIG.splitlines():
            header = cls.SECTION_RE.match(line)
            if header:
                section = header.group(2).strip()
                continue
            option = cls.COMMENTED_OPTION_RE.match(line)
            if option:
                found.setdefault(section, {})[option.group(2)] = option.group(3)
        return found

    def test_live_options_are_the_ones_with_no_default(self):
        """What stays live is what the code cannot supply for itself: the
        source on/off switches and the hostname placeholders the user has to
        replace.  Everything with a real fallback is commented out, so it is
        absent from the parsed stanza -- which is what lets the code's own
        default govern.

        The live keys are pinned as a COMPLETE SET, not by checking that
        today's commented-out options are absent.  A named-absence check only
        guards the options that already exist: a release that adds a new one
        live -- `retries = 3` in the stanza against a `get('retries', 5)` in
        the code -- would be the very drift this scheme exists to prevent,
        and would sail past a test that only looks for port and timeout.
        Adding a live key here has to be a deliberate act that edits this
        test.

        Values are compared through to_bool because a ConfigObj stanza yields
        strings where a plain dict yields bools, and airlink.py coerces on
        read."""
        airlink = self.installer_config()['AirLink']
        # [AirLink] itself carries no scalars: there is no poll option here
        # (the poll interval is hardcoded at 5 seconds).  .scalars is
        # ConfigObj's list of a section's non-section keys, so these are
        # complete sets, not spot checks.
        self.assertEqual(airlink.scalars, [])
        for name in self.SOURCE_SECTIONS:
            source = airlink[name]
            self.assertEqual(sorted(source.scalars), ['enable', 'hostname'],
                             name)
            # Sensor1 is on so that a fresh install works with no proxy.
            self.assertEqual(weeutil.weeutil.to_bool(source['enable']),
                             name == 'Sensor1', name)
        self.assertEqual(airlink['Proxy1']['hostname'], 'proxy1')
        self.assertEqual(airlink['Proxy2']['hostname'], 'proxy2')
        self.assertEqual(airlink['Sensor1']['hostname'], 'airlink')
        self.assertEqual(airlink['Sensor2']['hostname'], 'airlink2')

    def test_placeholder_hostnames_are_marked_as_placeholders(self):
        """Every hostname carries a PLACEHOLDER -- comment.  Three kinds of
        line share the stanza and the user has to tell them apart at a
        glance: a commented-out assignment (the value the extension supplies,
        uncomment only to pin it), a live setting that means what it says
        (enable), and a live setting whose value is deliberately fake.  Only
        the last kind breaks the extension if it is ignored, and it is the
        one that looks most like a working setting -- 'hostname = proxy1' is
        syntactically indistinguishable from a real answer.  The marker is
        what the comment LEADS with rather than something buried at the end
        of the prose.  weewx-purple and weewx-celestial mark theirs the same
        way.

        LEADS WITH is checked, not merely contains.  ConfigObj hands back
        one block for the key, and that block opens with the commented-out
        assignments and whatever prose introduces them -- so searching the
        joined block would pass on
        '# replace with the host name (PLACEHOLDER)', the very burying this
        forbids.  The hostname's own prose is what follows the LAST
        commented assignment in the block; its first line is what must
        carry the marker."""
        airlink = self.installer_config()['AirLink']
        for name in self.SOURCE_SECTIONS:
            # ConfigObj hands back the comment block attached to the key.
            block = [line.strip()
                     for line in airlink[name].comments['hostname']]
            assignments = [i for i, line in enumerate(block)
                           if self.COMMENTED_OPTION_RE.match(line)]
            self.assertTrue(assignments,
                            '%s: no commented assignment precedes hostname, '
                            'so this test is reading the wrong block' % name)
            prose = [line for line in block[assignments[-1] + 1:]
                     if line.startswith('# ')]
            self.assertTrue(prose, '%s: hostname carries no comment' % name)
            self.assertIn('PLACEHOLDER', prose[0], name)

    def test_commented_options_match_the_code_defaults(self):
        """The drift guard.  A commented-out option shows the user the value
        that will actually be used, so it must equal the fallback airlink.py
        applies when the key is absent -- and nothing but airlink.py governs
        it once the installer stops writing it live.

        WHICH SIDE MOVES WHEN THIS FAILS IS A JUDGEMENT, NOT A FORMALITY.
        Do not make it pass by editing the commented-out assignment to match
        the code.  While the option was written live, the installer's value
        is what every fresh install has actually been running and the code's
        fallback was never reached, so editing the assignment down to the
        fallback turns the test green while silently changing what new
        stations get.  Moving the fallback to match the installer is usually
        what preserves behavior; moving the assignment is a deliberate change
        of default and belongs in changes.md.  Existing stations are
        unaffected either way -- their weewx.conf already carries the value
        the installer wrote, and an upgrade never rewrites it.

        This is how the sensor timeout was settled: install.py had shown 2
        since the 2020 checkin while Source fell back to 10, so the fallback
        moved to 2.  weewx-purple hit the same drift the other way round
        (installer 15, fallback 10) and moved its fallback to 15."""
        commented = self.commented_options()
        for name in self.SOURCE_SECTIONS:
            options = dict(commented[name])
            source = Source({name: {}}, name, name.startswith('Proxy'))
            self.assertEqual(weeutil.weeutil.to_int(options.pop('port')),
                             source.port, name)
            self.assertEqual(weeutil.weeutil.to_int(options.pop('timeout')),
                             source.timeout, name)
            # Anything else commented out here is a default nothing checks.
            self.assertEqual(options, {}, name)
        # And nothing else is commented out, but for extra_verbose.
        elsewhere = {}
        for name, options in commented.items():
            if name not in self.SOURCE_SECTIONS:
                elsewhere.update(options)
        self.assertEqual(elsewhere, {'extra_verbose': 'true'})

    def test_the_stanza_is_commented(self):
        """The point of building the stanza from weewx.conf text rather than a
        dict: a fresh weewx.conf gets lines saying what each option is and
        which values are placeholders."""
        config = self.installer_config()
        self.assertTrue(config['AirLink'].comments['Proxy1'],
                        'the Proxy1 section ships with no comment')
        self.assertTrue(config['AirLink']['Sensor1'].comments['hostname'],
                        'the hostname placeholder ships with no comment')

    def test_merged_stanza_keeps_comments_in_their_own_section(self):
        """The placement rule, checked through the real merge.  ConfigObj
        attaches a comment block to the NEXT key, so a commented-out option
        that is last in its section attaches to the section that follows and
        is written out at the PARENT's indentation, where it reads as an
        option of the parent rather than of the block it documents.  Every
        source section therefore ends with a live key (hostname).  This
        merges the stanza the way weectl does -- weeutil.config's
        conditional_merge, which transfers comments along with the keys it
        creates -- and checks that every commented-out assignment lands
        indented with the section it belongs to."""
        # A weewx.conf with no [AirLink] yet.  Parsed from text rather than
        # built empty: ConfigObj takes its indent_type from what it read, and
        # a config that was never read indents nothing at all.
        merged = configobj.ConfigObj(io.StringIO(
            '[Station]\n    location = home\n'))
        weeutil.config.conditional_merge(merged, self.installer_config())
        out = io.BytesIO()
        merged.write(out)

        depth = 0
        seen = 0
        for line in out.getvalue().decode('utf-8').splitlines():
            header = self.SECTION_RE.match(line)
            if header:
                depth = len(header.group(1))
                continue
            option = self.COMMENTED_OPTION_RE.match(line)
            if option:
                seen += 1
                self.assertEqual(len(option.group(1)), 4 * depth,
                                 'wrong indentation, so it merged outside its '
                                 'section: %r' % line)
        # extra_verbose, and port and timeout in each of the four source
        # sections.
        self.assertEqual(seen, 1 + 2 * len(self.SOURCE_SECTIONS))

    # '## 4.0.1 (in development)' or '## 4.0 08/28/2026' -- changes.md's
    # release headings, the only lines in the file shaped like one.
    CHANGES_HEADING_RE = re.compile(
        r'^## (\d+(?:\.\d+)*)\s+(\(in development\)|\d\d/\d\d/\d{4})\s*$')

    @classmethod
    def top_changes_heading(cls):
        """The version and date of the newest changes.md heading."""
        with open(os.path.join(cls.REPO_DIR, 'changes.md'),
                  encoding='utf-8') as f:
            for line in f:
                found = cls.CHANGES_HEADING_RE.match(line)
                if found:
                    return found.group(1), found.group(2)
        raise AssertionError('changes.md carries no release heading')

    def test_changes_md_heading_agrees_with_the_version(self):
        """The fourth place a version number lives.  The lockstep test above
        pins install.py, the module and skin.conf to EACH OTHER, so all three
        can sit at the previous release while changes.md already heads the
        next one -- which is the normal state of a work tree and is fine
        while the heading is undated.  What is not fine is DATING that
        heading, which is how a release is declared, without bumping the
        three: the extension would then log the old version and weectl would
        report it for the new release, and nothing else would notice.

        So the rule follows the date.  Dated heading: it must equal the
        version.  '(in development)': it must be strictly AHEAD of the
        version, since a heading that merely repeats the shipped number
        documents nothing and would hide exactly the forgotten bump this
        guards."""
        heading, date = self.top_changes_heading()
        version = self.install_module().AirLinkInstaller()['version']
        as_ints = lambda v: tuple(int(part) for part in v.split('.'))
        if date == '(in development)':
            self.assertGreater(
                as_ints(heading), as_ints(version),
                'changes.md heads %s in development, but install.py already '
                'says %s -- date the heading or bump the version'
                % (heading, version))
        else:
            self.assertEqual(
                heading, version,
                'changes.md dated %s as released on %s, but install.py says '
                '%s -- a release must bump all three version places'
                % (heading, date, version))

    def test_the_version_is_in_lockstep(self):
        """install.py, the module and the skin all carry the version."""
        version = self.install_module().AirLinkInstaller()['version']
        self.assertEqual(version, user.airlink.WEEWX_AIRLINK_VERSION)
        skin_conf = os.path.join(self.REPO_DIR, 'skins', 'airlink', 'skin.conf')
        skin = configobj.ConfigObj(skin_conf)
        self.assertEqual(skin['Extras']['version'], version)

class TestI18n(unittest.TestCase):
    """The sample report's translation plumbing -- the same machinery
    weewx-purple ships: [Texts] is gettext-style (the English string IS the
    key; a report falls back to it one string at a time), observation labels
    ride [Labels] [[Generic]] and unit labels [Units] [[Labels]], all merged
    from lang/<lang>.conf over skin.conf."""

    REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    SKIN_DIR = os.path.join(REPO_DIR, 'skins', 'airlink')
    LANG_DIR = os.path.join(SKIN_DIR, 'lang')
    LANGUAGES = ['en', 'de', 'fr', 'nl', 'es', 'da', 'it', 'no', 'sv']
    # Seasons, which the shared vocabulary is pinned to, ships no Danish or
    # Swedish; every other language here must have a Seasons original.
    NOT_IN_SEASONS = {'da', 'sv'}

    @classmethod
    def lang_conf(cls, name: str) -> configobj.ConfigObj:
        return configobj.ConfigObj(os.path.join(cls.LANG_DIR, name),
                                   encoding='utf-8', file_error=True)

    @classmethod
    def rendered_keys(cls):
        """Every translation key the page can render, read from the
        $gettext("...")/$gettext(\'...\') literals in the template (keys are
        single-line literals by convention)."""
        with open(os.path.join(cls.SKIN_DIR, 'index.html.tmpl'),
                  encoding='utf-8') as f:
            found = re.findall(r'\$gettext\(\s*(?:"([^"]+)"|\'([^\']+)\')\s*\)',
                               f.read())
        assert found
        return {a or b for a, b in found}

    def test_installer_lists_lang_files(self):
        # Scraped rather than imported: this checks what the file LISTS,
        # which is a question about its text, not its behavior.
        with open(os.path.join(self.REPO_DIR, 'install.py'),
                  encoding='utf-8') as f:
            installed = set(re.findall(r"'skins/airlink/lang/(\w+\.conf)'",
                                       f.read()))
        on_disk = {name for name in os.listdir(self.LANG_DIR)
                   if name.endswith('.conf')}
        self.assertEqual(installed, on_disk)
        self.assertEqual(on_disk, {lang + '.conf' for lang in self.LANGUAGES})

    def test_en_conf_ships_exactly_what_renders(self):
        """Both directions: a rendered key missing from lang/en.conf fails,
        and an en.conf key nothing renders fails -- the English file is the
        reference dictionary for translators."""
        conf = self.lang_conf('en.conf')
        shipped = dict(conf['Texts'])
        rendered = self.rendered_keys()
        self.assertEqual(sorted(rendered - set(shipped)), [],
                         'rendered but not in en.conf')
        self.assertEqual(sorted(set(shipped) - rendered), [],
                         'in en.conf but never rendered')
        # English is the identity translation: every value equals its key.
        self.assertEqual([k for k, v in shipped.items() if v != k], [])

    def test_lang_files_consistent(self):
        """Every shipped lang file must parse, translate exactly en.conf's
        keys (a stale key would silently never render; a missing one ships
        an untranslated string), and carry the same [Labels] keys."""
        en = self.lang_conf('en.conf')
        for lang in self.LANGUAGES:
            conf = self.lang_conf(lang + '.conf')
            self.assertEqual(set(conf['Texts']), set(en['Texts']), lang)
            for key, val in dict(conf['Texts']).items():
                self.assertIsInstance(val, str, (lang, key))
                self.assertTrue(val, (lang, key))
            self.assertEqual(set(conf['Labels']['Generic']),
                             set(en['Labels']['Generic']), lang)

    @classmethod
    def lang_paths(cls):
        """Every (section-path, key) a shipped lang file sets, e.g.
        (('Labels', 'Generic'), 'pm2_5')."""
        found = set()

        def walk(section, path):
            for key in section.scalars:
                found.add((path, key))
            for name in section.sections:
                walk(section[name], path + (name,))

        for lang in cls.LANGUAGES:
            walk(cls.lang_conf(lang + '.conf'), ())
        return found

    def test_skin_conf_repeats_nothing_a_lang_file_sets(self):
        """skin.conf must not set anything any lang file sets.  WeeWX merges
        skin.conf back OVER the lang file when `lang` is set in skin.conf, so
        a repeated value shadows its translation -- a German page with
        English plot titles.  The forbidden set is DERIVED from the lang
        files rather than hardcoded, so a translator who starts localizing a
        new key (say [[month_images]] x_label_format) is told that skin.conf
        must give it up, instead of having the translation silently die."""
        skin = configobj.ConfigObj(os.path.join(self.SKIN_DIR, 'skin.conf'),
                                   encoding='utf-8', file_error=True)
        clashes = []
        for path, key in sorted(self.lang_paths()):
            section = skin
            for name in path:
                if name not in section:
                    break
                section = section[name]
            else:
                if key in section:
                    clashes.append('/'.join(path + (key,)))
        self.assertEqual(clashes, [],
                         'skin.conf repeats values the lang files set')

    def test_skin_conf_repeats_no_translatable_string(self):
        """skin.conf must carry no [Labels]/[Texts]/[Units] [[Labels]] of
        its own.  WeeWX merges skin.conf back OVER the lang file when `lang`
        is set in skin.conf, so anything repeated here would shadow its
        translation -- a German page with English plot titles.  The lang
        files are the single source for every translatable string."""
        skin = configobj.ConfigObj(os.path.join(self.SKIN_DIR, 'skin.conf'),
                                   encoding='utf-8', file_error=True)
        self.assertNotIn('Labels', skin)
        self.assertNotIn('Texts', skin)
        self.assertNotIn('Labels', skin.get('Units', {}))
        # The year axis is language-specific: skin.conf setting it would
        # shadow every lang file's value.  The asymmetry is the point --
        # day/week/month are %H:%M and %d, language-neutral, no lang file
        # supplies them, and stripping them here would silently drop those
        # axes to the ImageGenerator default.
        self.assertNotIn('x_label_format',
                         skin['ImageGenerator']['year_images'])
        for period in ['day_images', 'week_images', 'month_images']:
            self.assertIn('x_label_format',
                          skin['ImageGenerator'][period], period)
        # And en.conf still supplies what skin.conf no longer does.
        en = self.lang_conf('en.conf')
        self.assertEqual(sorted(en['Labels']['Generic']),
                         ['airlink_dew_point', 'airlink_heat_index',
                          'airlink_hum', 'airlink_temp', 'airlink_wet_bulb',
                          'pm10_0', 'pm1_0', 'pm2_5', 'pm2_5_aqi'])

    def test_every_lang_file_sets_the_year_axis_format(self):
        """Every lang file must set the year plot's x_label_format.  Without
        it a report set back to this language under a different [[Defaults]]
        lang keeps the other language's date order -- skin.conf no longer
        supplies a fallback."""
        for lang in self.LANGUAGES:
            conf = self.lang_conf(lang + '.conf')
            self.assertIn('ImageGenerator', conf, lang)
            fmt = conf['ImageGenerator']['year_images']['x_label_format']
            self.assertTrue(fmt, lang)

    def test_no_lang_file_carries_unit_labels(self):
        """A [Units] [[Labels]] entry in a lang file can never take effect, so
        none may ship: airlink.py registers 'aqi'/'aqi_color' in WeeWX's
        process-global default_unit_label_dict, and Formatter reads that ahead
        of any skin or lang setting.  A translator copying en.conf would
        otherwise translate a section that does nothing, silently."""
        for lang in self.LANGUAGES:
            conf = self.lang_conf(lang + '.conf')
            self.assertNotIn('Units', conf, lang)

    def test_weewx_still_prefers_the_global_unit_label(self):
        """The precedence the test above rests on.  If a future WeeWX ever
        let the skin's unit_label_dict win, this fails and the lang files
        could -- and should -- start carrying [Units] again."""
        formatter = weewx.units.Formatter(
            unit_label_dict={'aqi': ' TRANSLATED', 'aqi_color': ' TRANSLATED'})
        for unit in ['aqi', 'aqi_color']:
            self.assertEqual(formatter.get_label_string(unit),
                             weewx.units.default_unit_label_dict[unit], unit)

    def test_every_language_keeps_the_location_placeholder(self):
        """The page heading is built with
        `$gettext("{location} Air Quality").format(location=...)`, so every
        translation of that key must still carry a literal `{location}`.
        A translator who localizes the placeholder itself, or drops it,
        turns every report cycle into a KeyError or silently loses the
        station's name -- and the phrase is deliberately translated whole,
        preposition included, so it is an easy thing to get wrong."""
        key = '{location} Air Quality'
        for lang in self.LANGUAGES:
            texts = self.lang_conf(lang + '.conf')['Texts']
            self.assertIn(key, texts, lang)
            self.assertIn('{location}', texts[key], (lang, texts[key]))
            # Exactly one slot, and no other format field to trip .format().
            self.assertEqual(texts[key].count('{'), 1, (lang, texts[key]))
            self.assertEqual(texts[key].count('}'), 1, (lang, texts[key]))

    def test_matches_weewx_seasons_vocabulary(self):
        """The plot-period tabs are copied from WeeWX's own Seasons lang
        files; if a sibling weewx checkout is present, pin them to it."""
        seasons_lang = os.path.join(self.REPO_DIR, '..', 'weewx', 'src',
                                    'weewx_data', 'skins', 'Seasons', 'lang')
        if not os.path.isdir(seasons_lang):
            self.skipTest('no ../weewx checkout')
        ours = self.rendered_keys()
        for lang in self.LANGUAGES:
            if lang == 'en':
                continue
            path = os.path.join(seasons_lang, lang + '.conf')
            # Named, not skipped on a missing file: a blanket skip would stop
            # pinning a language Seasons does ship.  And a name here that
            # Seasons has since gained is stale, and fails.
            self.assertEqual(os.path.exists(path), lang not in self.NOT_IN_SEASONS, lang)
            if lang in self.NOT_IN_SEASONS:
                continue
            seasons = configobj.ConfigObj(
                os.path.join(seasons_lang, lang + '.conf'),
                encoding='utf-8', file_error=True)
            conf = self.lang_conf(lang + '.conf')
            shared = ours & set(seasons['Texts'])
            self.assertEqual(shared,
                             {'Day', 'Week', 'Month', 'Year', 'History'}, lang)
            for key in shared:
                self.assertEqual(conf['Texts'][key], seasons['Texts'][key],
                                 (lang, key))


class TestSkinCategoryTable(unittest.TestCase):
    """The sample report's template names the six EPA categories and paints a six
    segment dial.  Both key off one list, $aqi_tops, and both must keep
    step with AQI.compute_pm2_5_aqi_color() in bin/user/airlink.py -- the
    page is the only place the categories are spelled out in words, and a
    palette or breakpoint change there would otherwise leave the page
    quietly mislabeling readings."""

    REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    TEMPLATE = os.path.join(REPO_DIR, 'skins', 'airlink', 'index.html.tmpl')

    @classmethod
    def template(cls) -> str:
        with open(cls.TEMPLATE, encoding='utf-8') as f:
            return f.read()

    @classmethod
    def aqi_tops(cls):
        m = re.search(r'#set \$aqi_tops = \[([^\]]+)\]', cls.template())
        assert m, 'the template no longer sets $aqi_tops'
        return [int(part) for part in m.group(1).split(',')]

    def test_tops_are_the_color_boundaries(self):
        """Every ceiling in $aqi_tops is a real category boundary, and there
        are no boundaries the template does not know about."""
        tops = self.aqi_tops()
        boundaries = [aqi for aqi in range(1, 601)
                      if AQI.compute_pm2_5_aqi_color(aqi)
                      != AQI.compute_pm2_5_aqi_color(aqi - 1)]
        self.assertEqual(boundaries, [top + 1 for top in tops])

    def test_one_name_and_one_sentence_per_category(self):
        """Six ceilings' worth of categories means six names and six health
        sentences; a short list would raise IndexError mid-render, and only
        for readings that reach the missing category."""
        template = self.template()
        wanted = len(self.aqi_tops()) + 1
        for listname in ('aqi_names', 'aqi_blurbs'):
            self.assertEqual(
                len(re.findall(r'#silent \$%s\.append\(' % listname, template)),
                wanted, listname)

    def test_the_days_block_gates_on_pm2_5(self):
        """The tiles and the hourly strip must be gated on
        `$day.pm2_5.has_data`, never on `$day.pm2_5_aqi.has_data`: a NULL
        pm2_5 in the day's FIRST record makes the latter False while every
        aggregate the block reads still answers, so the block would vanish
        for the rest of the day after exactly the outage 3.0's catch-up
        exists to describe.  See
        TestGetAggregate.test_a_leading_null_does_not_hide_the_days_aggregates.

        Comment lines are stripped first: the template explains this in
        prose, and the prose names the spelling it is warning against."""
        directives = '\n'.join(line for line in self.template().splitlines()
                                if not line.lstrip().startswith('##'))
        self.assertIn('#if $day.pm2_5.has_data', directives)
        self.assertNotIn('$day.pm2_5_aqi.has_data', directives)

    def test_dial_segments_are_the_extension_palette(self):
        """The dial's segment colors are literals -- the one place a color
        is not asked of the pm2_5_aqi_color xtype -- so pin them to it."""
        strokes = re.findall(r'<path d="[^"]+" fill="none" stroke="(#[0-9a-f]{6})"',
                             self.template())
        tops = self.aqi_tops()
        # One representative AQI per category: each ceiling, then a value
        # above the last ceiling for the open-ended top category.
        expected = ['#%06x' % AQI.compute_pm2_5_aqi_color(aqi)
                    for aqi in tops + [tops[-1] + 100]]
        self.assertEqual(strokes, expected)


class TestSkinRendersOnEveryPython(unittest.TestCase):
    """weewx-purple issue #18: the page did not render on Python 3.11 --
    "cannot find 'aqi_tops'".  Cheetah compiles `$name` to a lookup in the
    locals of the frame evaluating it.  A comprehension ran in a frame of its
    own until Python 3.12 (PEP 709), and a generator expression or a lambda
    still does, so a #set variable read inside one is not found.  From 3.12 on
    the page renders either way, so rendering it here would not catch this;
    the template is compiled instead, and the generated Python searched."""

    TEMPLATE = TestSkinCategoryTable.TEMPLATE

    @staticmethod
    def nested_frame_lookups(source: str) -> List[str]:
        """The #set variables `source` reads from inside a comprehension,
        generator expression or lambda.  A comprehension's first iterable is
        evaluated in the enclosing frame and so is not searched, and neither
        are its own loop variables or a lambda's arguments.  A name nothing
        assigns comes from the search list, which every frame reaches."""
        tree = ast.parse(str(Compiler(source=source)))
        assigned = {node.id for node in ast.walk(tree)
                    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
        found = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
                own = {name.id for gen in node.generators
                       for name in ast.walk(gen.target) if isinstance(name, ast.Name)}
                inner = ([node.key, node.value] if isinstance(node, ast.DictComp)
                         else [node.elt])
                inner += [cond for gen in node.generators for cond in gen.ifs]
                inner += [gen.iter for gen in node.generators[1:]]
            elif isinstance(node, ast.Lambda):
                own = {arg.arg for arg in ast.walk(node.args) if isinstance(arg, ast.arg)}
                inner = [node.body]
            else:
                continue
            for part in inner:
                for call in ast.walk(part):
                    if (isinstance(call, ast.Call)
                            and isinstance(call.func, ast.Name)
                            and call.func.id in ('VFFSL', 'VFSL')
                            and len(call.args) > 1
                            and isinstance(call.args[1], ast.Constant)
                            and isinstance(call.args[1].value, str)):
                        name = call.args[1].value.split('.')[0]
                        if name in assigned and name not in own:
                            found.append(name)
        return found

    def test_the_page_reads_no_set_variable_from_a_nested_frame(self):
        with open(self.TEMPLATE, encoding='utf-8') as f:
            self.assertEqual(self.nested_frame_lookups(f.read()), [])

    def test_the_search_agrees_with_cheetah(self):
        """The oracle: an empty result above proves nothing unless the search
        flags what fails.  Each case is also rendered, so the verdict is
        Cheetah's own.  The comprehension fails only before 3.12; the
        generator expression and the lambda fail on every Python, and so show
        the search is right on this one."""
        head = '#set $tops = [50, 100]\n#set $aqi = 75\n'
        cases = [
            ('$len([t for t in $tops if $aqi > t])', ['aqi'], sys.version_info >= (3, 12)),
            ('$len(list(t for t in $tops if $aqi > t))', ['aqi'], False),
            ('#set $f = lambda t: t > $aqi\n$f(1)', ['aqi'], False),
            ('$len([$t for $t in $tops if $t > 60])', [], True),
            ('$len(list(t for t in $tops if t > 60))', [], True),
            ('$len(list(t for t in $tops if $day > t))', [], True),
        ]
        for body, flagged, renders in cases:
            source = head + body + '\n'
            with self.subTest(body=body):
                self.assertEqual(self.nested_frame_lookups(source), flagged)
                try:
                    str(Template(source=source, searchList=[{'day': 60}]))
                    rendered = True
                except NotFound:
                    rendered = False
                self.assertEqual(rendered, renders)


class TestSkinHeading(unittest.TestCase):
    """The page heading is built from [Station] location -- the one
    user-written string the sample report renders.  It reaches both <title>
    and <h1> as element content."""

    TEMPLATE = TestSkinCategoryTable.TEMPLATE

    @classmethod
    def directives(cls):
        """The template with its ## comment lines stripped: the prose below
        quotes the very spellings these tests assert on."""
        with open(cls.TEMPLATE, encoding='utf-8') as f:
            return [line for line in f.read().splitlines()
                    if not line.lstrip().startswith('##')]

    def test_the_location_is_escaped_before_the_heading_is_built(self):
        """`encoding = html_entities` transcodes non-ASCII; it does NOT escape
        markup.  Without an explicit escape a location carrying & or < emits
        raw markup into <title> and <h1> -- verified to fail the Nu validator,
        which is what guards the shipped pages.  The escape must also come
        BEFORE .format() substitutes the location into the translated phrase;
        escaping afterwards would mangle the phrase's own punctuation in
        languages that carry any."""
        directives = self.directives()
        escapes = [i for i, l in enumerate(directives) if 'html.escape($site' in l]
        headings = [i for i, l in enumerate(directives)
                    if '.format(location=$site)' in l]
        self.assertEqual(len(escapes), 1, 'expected exactly one escape of $site')
        self.assertEqual(len(headings), 1, 'expected exactly one heading build')
        self.assertLess(escapes[0], headings[0],
                        'the location must be escaped before it is substituted')
        self.assertIn('#import html', directives)

    def test_the_escape_leaves_apostrophes_alone(self):
        """quote=False: both uses are element content, not attributes, and a
        station called "Coeur d'Alene" must not render as "Coeur d&#x27;Alene"."""
        line = [l for l in self.directives() if 'html.escape($site' in l][0]
        self.assertIn('quote=False', line)


class TestWeewxVersionFloor(unittest.TestCase):
    """The WeeWX 4.6 floor, raised in 4.0.  4.6 is where $lang and $gettext
    arrived; the sample report uses both unconditionally and Cheetah echoes an
    unknown placeholder verbatim, so an older WeeWX renders the template's
    own source text."""

    REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def check(self, version):
        with mock.patch.object(user.airlink.weewx, '__version__', version):
            return user.airlink.weewx_version_at_least((4, 6))

    def test_rejects_below_4_6(self):
        for version in ['3.9.2', '4', '4.0.0', '4.5.1', '4.5.1a1']:
            self.assertFalse(self.check(version), version)

    def test_accepts_4_6_and_later(self):
        for version in ['4.6', '4.6.0', '4.6.2', '4.9.1', '5', '5.0.0',
                        '5.1.0b1', '5.5.0']:
            self.assertTrue(self.check(version), version)

    def test_the_4_10_series_is_newer_than_4_6(self):
        """The trap a plain string compare falls into: '4.10.0' < '4.6' is
        True as text, which would reject the whole last WeeWX 4 series."""
        for version in ['4.10.0', '4.10.2']:
            self.assertLess(version, '4.6')          # as text
            self.assertTrue(self.check(version), version)  # but accepted

    def test_installer_states_the_same_floor(self):
        """install.py carries its own copy of the check (it cannot import the
        extension), so the two must not drift.  Exercised, not just grepped:
        a divergence in the parsing would otherwise pass unnoticed."""
        with open(os.path.join(self.REPO_DIR, 'install.py'),
                  encoding='utf-8') as f:
            source = f.read()
        self.assertIn('weewx_version_at_least((4, 6))', source)
        self.assertIn('requires WeeWX 4.6 or later', source)

        installer = load_install_module('airlink_install_floor')
        for version in ['3.9.2', '4', '4.0.0', '4.5.1', '4.5.1a1']:
            with mock.patch.object(installer.weewx, '__version__', version):
                self.assertFalse(
                    installer.weewx_version_at_least((4, 6)), version)
        for version in ['4.6', '4.6.0', '4.9.1', '4.10.0', '4.10.2', '5',
                        '5.0.0', '5.1.0b1', '5.5.0', 'v5.0', '']:
            with mock.patch.object(installer.weewx, '__version__', version):
                self.assertTrue(
                    installer.weewx_version_at_least((4, 6)), version)

    def test_an_unparseable_version_is_accepted(self):
        """Failing open, deliberately.  Wrongly allowing an old WeeWX costs a
        sample report that renders its own $gettext placeholders; wrongly refusing
        a good one kills weewxd at import."""
        for version in ['v5.0', '', 'unknown', '4.x']:
            self.assertTrue(self.check(version), version)

    def test_but_not_when_the_parsed_prefix_already_settles_it(self):
        """Failing open must not override what we already know: '3.x' is
        below 4.6 whatever the x, and must be refused exactly as '3.9.2'
        is."""
        for version in ['3.x', '2.anything', '3']:
            self.assertFalse(self.check(version), version)


ARCHIVE_COLUMNS = ('pm1_0', 'pm2_5', 'pm10_0')

def make_archive(directory: str, records=()) -> dict:
    """A real SQLite archive, with daily summaries, under `directory`: the
    three particulate columns WeeWX's schema carries, filled with `records`.
    Returns the database dict."""
    schema = {
        'table': [('dateTime', 'INTEGER NOT NULL UNIQUE PRIMARY KEY'),
                  ('usUnits', 'INTEGER NOT NULL'),
                  ('interval', 'INTEGER NOT NULL')]
                 + [(name, 'REAL') for name in ARCHIVE_COLUMNS],
        'day_summaries': [(name, 'scalar') for name in ARCHIVE_COLUMNS],
    }
    db_dict = {'database_name': 'weewx.sdb', 'driver': 'weedb.sqlite',
               'SQLITE_ROOT': directory}
    with weewx.manager.DaySummaryManager.open_with_create(db_dict, schema=schema) as manager:
        if records:
            manager.addRecord(list(records), log_success=False)
    return db_dict

def pm_records(start_ts: int, stop_ts: int, step: int, pm2_5=8.0, extra=()):
    """Records every `step` seconds from start_ts through stop_ts, all at
    `pm2_5`, plus `extra` (dateTime, pm2_5) pairs off the grid."""
    records = [{'dateTime': ts, 'usUnits': weewx.US, 'interval': step // 60,
                'pm2_5': pm2_5} for ts in range(start_ts, stop_ts + 1, step)]
    records += [{'dateTime': ts, 'usUnits': weewx.US, 'interval': step // 60,
                 'pm2_5': value} for ts, value in extra]
    return sorted(records, key=lambda r: r['dateTime'])


class LosAngelesTime:
    """Runs a test class in America/Los_Angeles, where the clock changes
    these tests are about happen, and puts TZ back afterwards -- deleting it
    if it was unset, since TZ='' means UTC rather than the system zone."""

    @classmethod
    def set_zone(cls):
        cls._old_tz = os.environ.get('TZ')
        os.environ['TZ'] = 'America/Los_Angeles'
        time.tzset()

    @classmethod
    def restore_zone(cls):
        if cls._old_tz is None:
            del os.environ['TZ']
        else:
            os.environ['TZ'] = cls._old_tz
        time.tzset()


# Report times either side of the two 2026-27 clock changes, as UTC epochs:
# a local time cannot name the second 01:10 on fall-back night.
FALL_0110_PDT = 1793520600    # 2026-11-01 01:10 PDT, before the change
FALL_0110_PST = 1793524200    # 2026-11-01 01:10 PST, in the repeated hour
FALL_0310_PST = 1793531400    # 2026-11-01 03:10 PST
FALL_2330_PST = 1793604600    # 2026-11-01 23:30 PST, still within a day of it
SPRING_0305_PDT = 1805018700  # 2027-03-14 03:05 PDT, just after the change
SPRING_1005_PDT = 1805043900  # 2027-03-14 10:05 PDT
SPRING_0230_PDT = 1805103000  # 2027-03-15 02:30 PDT, still within a day of it
PLAIN_1005_PDT = 1792515900   # 2026-10-20 10:05 PDT, no change in sight


class TestAggregateChainOrder(AirLinkServiceTestCase):
    """The service registers the AQI xtype AHEAD of WeeWX's own, so its
    get_aggregate answers for both AQI types.  Registered behind them, WeeWX
    5's XTypeTable answers avg, min and max by walking the records: the
    mean of the per-record AQIs instead of the AQI of the mean pm2_5, and
    the min and max of the colors as plain integers.  The registration here
    is the service's own, against a real archive, so the whole chain runs
    as it does in weewxd.  (WeeWX 4's XTypeTable, from 4.9, has no
    get_aggregate, so there the order never mattered for aggregates.)"""

    STOP = PLAIN_1005_PDT

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        # Six records at 20.0 (AQI 68, Moderate, yellow), then six at 150.0
        # (AQI 225, Very Unhealthy, purple).
        records = [{'dateTime': self.STOP - 3600 + 300 * i, 'usUnits': weewx.US,
                    'interval': 5, 'pm2_5': 20.0 if i <= 6 else 150.0}
                   for i in range(1, 13)]
        self.manager = weewx.manager.DaySummaryManager.open(make_archive(self.tmp, records))
        self.addCleanup(self.manager.close)
        self.span = weeutil.weeutil.TimeSpan(self.STOP - 3600, self.STOP)
        self.make_airlink(proxy=False)

    def aggregate(self, obs_type, aggregate_type):
        return weewx.xtypes.get_aggregate(obs_type, self.span, aggregate_type, self.manager)[0]

    def test_the_average_is_the_aqi_of_the_average_pm2_5(self):
        aqi = AQI.compute_pm2_5_aqi(85.0)    # the mean of six 20s and six 150s
        self.assertEqual(self.aggregate('pm2_5_aqi', 'avg'), aqi)
        self.assertEqual(self.aggregate('pm2_5_aqi_color', 'avg'),
                         AQI.compute_pm2_5_aqi_color(aqi))

    def test_the_peak_and_low_colors_follow_the_reading(self):
        """Yellow, 0xffff00, is the largest of the six EPA colors as an
        integer, so a max over raw colors paints a Very Unhealthy hour
        yellow."""
        self.assertEqual(self.aggregate('pm2_5_aqi_color', 'max'), 0x8f3f97)
        self.assertEqual(self.aggregate('pm2_5_aqi_color', 'min'), 0xffff00)

    def test_a_second_service_registers_nothing_more(self):
        """weewxd builds a new engine, and so a new AirLink, after some
        errors without leaving the process; the xtype list and the
        accumulator config outlive it.  The second service must not stack a
        second AQI at the front, nor a second set of extractors."""
        xtypes_after_first = list(weewx.xtypes.xtypes)
        maps_after_first = list(weewx.accum.accum_dict.maps)
        self.make_airlink(proxy=False)
        self.assertEqual(weewx.xtypes.xtypes, xtypes_after_first)
        self.assertEqual(weewx.accum.accum_dict.maps, maps_after_first)
        self.assertEqual(sum(isinstance(x, AQI) for x in weewx.xtypes.xtypes), 1)

    def test_other_types_pass_by_without_a_log_line(self):
        """At the front of the chain, every scalar lookup on the station
        reaches AQI first; one that is not AQI's is turned away before any
        logging is done."""
        with mock.patch.object(user.airlink.log, 'debug') as debug:
            with self.assertRaises(weewx.UnknownType):
                AQI.get_scalar('outTemp', {'outTemp': 70.0, 'usUnits': weewx.US})
        debug.assert_not_called()

    def test_the_options_weewx_passes_are_accepted(self):
        """Report tags pass their options along.  Without **option_dict,
        AQI raised TypeError on every such call -- for every type, now that
        it is first -- and WeeWX retried it without them."""
        record = {'dateTime': self.STOP, 'usUnits': weewx.US, 'pm2_5': 20.0}
        self.assertEqual(AQI.get_scalar('pm2_5_aqi', record, self.manager, trend={})[0],
                         AQI.compute_pm2_5_aqi(20.0))
        _, stop, data = AQI.get_series('pm2_5_aqi', self.span, self.manager, trend={})
        self.assertEqual(len(stop[0]), 12)
        _, stop, data = AQI.get_series('pm2_5_aqi', self.span, self.manager,
                                       aggregate_type='avg', aggregate_interval=3600, trend={})
        self.assertEqual(data[0], [AQI.compute_pm2_5_aqi(85.0)])


class TestDaySummaryMinMax(unittest.TestCase):
    """Over whole days AQI reads min and max from the pm2_5 day summaries.
    A day whose pm2_5 was NULL throughout -- an outage's catch-up records --
    has a NULL min and max there, and must not blank the span's."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.day1 = int(weeutil.weeutil.startOfDay(PLAIN_1005_PDT))
        self.day2 = int(weeutil.weeutil.startOfDay(self.day1 + 86400 + 7200))
        self.day3 = int(weeutil.weeutil.startOfDay(self.day2 + 86400 + 7200))
        records = pm_records(self.day1 + 1800, self.day2, 1800, pm2_5=20.0)
        records += pm_records(self.day2 + 1800, self.day2 + 7200, 1800, pm2_5=None)
        self.manager = weewx.manager.DaySummaryManager.open(make_archive(self.tmp, records))
        self.addCleanup(self.manager.close)

    def test_a_day_with_no_pm2_5_does_not_blank_the_low(self):
        span = weeutil.weeutil.TimeSpan(self.day1, self.day3)
        aqi = AQI.compute_pm2_5_aqi(20.0)
        for obs_type, value in [('pm2_5_aqi', aqi),
                                ('pm2_5_aqi_color', AQI.compute_pm2_5_aqi_color(aqi))]:
            for aggregate_type in ('min', 'max'):
                with self.subTest(obs_type=obs_type, aggregate_type=aggregate_type):
                    self.assertEqual(AQI.get_aggregate(obs_type, span, aggregate_type,
                                                       self.manager)[0], value)


class TestPastSpans(LosAngelesTime, unittest.TestCase):
    """past_spans() builds the hourly strip's 24 hours from elapsed seconds.
    It is called here exactly as the template calls it, with a real
    TimespanBinder for $day over a real archive, at report times on both
    sides of both clock changes, and the hours are read back through the
    AQI xtype at the front of the chain, as the service registers it.

    What it replaced -- $span($hour_delta=24) bucketed by .series() -- gave
    25 cells' worth of hours in 24 cells on fall-back day, one of them two
    hours long, dropped the newest hour inside the repeated hour, and gave
    23 cells for a day after spring-forward."""

    DST_TIMES = [FALL_0110_PDT, FALL_0110_PST, FALL_0310_PST, FALL_2330_PST,
                 SPRING_0305_PDT, SPRING_1005_PDT, SPRING_0230_PDT, PLAIN_1005_PDT]

    @classmethod
    def setUpClass(cls):
        cls.set_zone()

    @classmethod
    def tearDownClass(cls):
        cls.restore_zone()

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        orig_xtypes = list(weewx.xtypes.xtypes)
        weewx.xtypes.xtypes.insert(0, AQI())
        self.addCleanup(weewx.xtypes.xtypes.__setitem__, slice(None), orig_xtypes)

    def day(self, name, records, report_time):
        """$day as the report engine builds it, over a fresh archive."""
        directory = os.path.join(self.tmp, name)
        os.makedirs(directory)
        manager = weewx.manager.DaySummaryManager.open(make_archive(directory, records))
        self.addCleanup(manager.close)
        def db_lookup(data_binding=None):
            self.assertEqual(data_binding, 'wx_binding')
            return manager
        return weewx.tags.TimespanBinder(
            weeutil.weeutil.archiveDaySpan(report_time), db_lookup,
            data_binding='wx_binding', context='day',
            formatter=weewx.units.Formatter(), converter=weewx.units.Converter(),
            trend={'time_delta': 10800})

    def test_twenty_four_elapsed_hours_ending_at_the_report(self):
        """Half-hourly records over the last 25 hours, every one at 8.0,
        except one 60 s inside the oldest hour and one 60 s inside the newest:
        each must land in its own end hour and nowhere else, which a span
        out by even a minute would break."""
        for report_time in self.DST_TIMES:
            with self.subTest(report=time.strftime('%Y-%m-%d %H:%M %Z',
                                                   time.localtime(report_time))):
                oldest, newest = report_time - 86400 + 60, report_time - 60
                day = self.day(str(report_time), pm_records(
                    report_time - 25 * 3600, report_time, 1800,
                    extra=[(oldest, 100.0), (newest, 200.0)]), report_time)
                spans = past_spans(day, report_time, 24, 3600)

                self.assertEqual(len(spans), 24)
                self.assertEqual(spans[-1].end.raw, report_time)
                for earlier, later in zip(spans, spans[1:]):
                    self.assertEqual(later.start.raw, earlier.end.raw)
                for span in spans:
                    self.assertEqual(span.end.raw - span.start.raw, 3600)

                peaks = [span.pm2_5.max.raw for span in spans]
                self.assertEqual(peaks, [100.0] + [8.0] * 22 + [200.0])
                # The newest hour holds 8.0 at -30 min and at the report
                # time, plus the 200.0: the AQI of their mean, not the mean
                # of their AQIs.
                aqi = AQI.compute_pm2_5_aqi((8.0 + 8.0 + 200.0) / 3)
                self.assertEqual(spans[-1].pm2_5_aqi.avg.raw, aqi)
                self.assertEqual(spans[-1].pm2_5_aqi_color.avg.raw,
                                 AQI.compute_pm2_5_aqi_color(aqi))

    def test_a_gap_is_an_empty_hour_in_its_place(self):
        """Two hours with no records, five to three hours back: still 24
        spans, those two answering None (the template's gray cell) and every
        other one its reading, so nothing closes up and shifts.  WeeWX 4's
        get_series dropped None buckets, which shifted the cells there."""
        report_time = FALL_0310_PST
        records = [r for r in pm_records(report_time - 25 * 3600, report_time, 1800)
                   if not report_time - 5 * 3600 < r['dateTime'] <= report_time - 3 * 3600]
        day = self.day('gap', records, report_time)
        spans = past_spans(day, report_time, 24, 3600)
        self.assertEqual(len(spans), 24)
        aqi = AQI.compute_pm2_5_aqi(8.0)
        self.assertEqual([span.pm2_5_aqi.avg.raw for span in spans],
                         [aqi] * 19 + [None, None] + [aqi] * 3)
        self.assertEqual(spans[19].pm2_5_aqi_color.avg.raw, None)

    def test_the_spans_carry_days_formatting_and_binding(self):
        day = self.day('carry', pm_records(PLAIN_1005_PDT - 7200, PLAIN_1005_PDT, 1800),
                       PLAIN_1005_PDT)
        span = past_spans(day, PLAIN_1005_PDT, 24, 3600)[-1]
        self.assertIs(span.db_lookup, day.db_lookup)
        self.assertEqual(span.data_binding, 'wx_binding')
        self.assertIs(span.formatter, day.formatter)
        self.assertIs(span.converter, day.converter)
        self.assertEqual(span.option_dict, {'trend': {'time_delta': 10800}})
        self.assertEqual(span.context, 'day')

    def test_a_young_archive_gets_only_the_hours_it_has(self):
        """First record exactly three hours back: the hour ending AT it holds
        that one record and is left out anyway.  That is WeeWX 5's own rule
        for get_series -- no bucket ending at or before the first record --
        and past_spans keeps it, so the strip matches what WeeWX 5 drew."""
        day = self.day('young', pm_records(FALL_0310_PST - 3 * 3600, FALL_0310_PST, 1800),
                       FALL_0310_PST)
        spans = past_spans(day, FALL_0310_PST, 24, 3600)
        self.assertEqual([span.end.raw for span in spans],
                         [FALL_0310_PST - 7200, FALL_0310_PST - 3600, FALL_0310_PST])

    def test_hours_past_the_archives_end_are_left_out(self):
        """The last record 90 minutes before the report time: the newest
        hour starts after it and is left out, the one before is kept.  No
        template reaches this -- the report time is always a record's -- so
        it is driven here directly."""
        last = PLAIN_1005_PDT - 5400
        day = self.day('ended', pm_records(PLAIN_1005_PDT - 25 * 3600, last, 1800),
                       PLAIN_1005_PDT)
        spans = past_spans(day, PLAIN_1005_PDT, 24, 3600)
        self.assertEqual(len(spans), 23)
        self.assertEqual(spans[-1].end.raw, PLAIN_1005_PDT - 3600)

    def test_an_empty_archive_gets_none(self):
        day = self.day('empty', (), PLAIN_1005_PDT)
        self.assertEqual(past_spans(day, PLAIN_1005_PDT, 24, 3600), [])


class TestSkinRender(LosAngelesTime, unittest.TestCase):
    """The sample report rendered by WeeWX's own report engine -- the path
    `weectl report run` takes -- over real archives, CheetahGenerator only
    (no plots are drawn).  This is what proves the template's own wiring:
    that it imports past_spans, calls it with $day and the report time, and
    turns the spans into cells and axis labels.  Each scenario is rendered
    once, in setUpClass.

    - fall: the report in the repeated hour, 01:10 PST on 2026-11-01, with
      the last three elapsed hours Moderate and the rest Good.
    - spring: 10:05 PDT on 2027-03-14, the morning after spring-forward.
    - enc: an ordinary day, the report's lang written with an encoding,
      de.UTF-8.  WeeWX loads lang/de.conf for it, but the $lang it hands the
      template keeps the encoding: 5.1 and later strip only a country.
    - mod: the same day with lang = de@euro, a POSIX modifier, which every
      WeeWX version hands the template unreduced (and loads no lang file for,
      so the page itself is in English).
    - lang: the same day with lang = de_DE.UTF-8, and $lang as WeeWX 4.6
      through 5.0 hand it over: raw, country and all.  The SkinInfo patch
      stands in for those versions; this suite runs on a later one."""

    REPO_DIR = TestSkinCategoryTable.REPO_DIR

    html: Dict[str, str] = {}

    @classmethod
    def setUpClass(cls):
        cls.set_zone()
        cls.tmp = tempfile.mkdtemp()
        orig_xtypes = list(weewx.xtypes.xtypes)
        weewx.xtypes.xtypes.insert(0, AQI())
        try:
            cls.render_all()
        except BaseException:
            # tearDownClass does not run after a failed setUpClass.
            cls.tearDownClass()
            raise
        finally:
            weewx.xtypes.xtypes[:] = orig_xtypes

    @classmethod
    def render_all(cls):
        cls.html = {
            'fall': cls.render('fall', FALL_0110_PST, 'en', moderate_hours=3),
            'spring': cls.render('spring', SPRING_1005_PDT, 'en'),
            'enc': cls.render('enc', PLAIN_1005_PDT, 'de.UTF-8'),
            'mod': cls.render('mod', PLAIN_1005_PDT, 'de@euro'),
        }
        original_init = weewx.cheetahgenerator.SkinInfo.__init__
        def raw_lang(self, generator):
            original_init(self, generator)
            self.lang = generator.skin_dict.get('lang', 'en')
        with mock.patch.object(weewx.cheetahgenerator.SkinInfo, '__init__', raw_lang):
            cls.html['lang'] = cls.render('lang', PLAIN_1005_PDT, 'de_DE.UTF-8')

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)
        cls.restore_zone()

    @classmethod
    def render(cls, name, report_time, lang, moderate_hours=0) -> str:
        """Render the report at `report_time` over a fresh archive of
        half-hourly records, the last AT the report time, reaching back 26
        hours -- past the strip's 24 even on fall-back day -- and return
        index.html.  Every record is 8.0 (Good) except those in the last
        `moderate_hours` elapsed hours, which are 20.0 (Moderate)."""
        root = os.path.join(cls.tmp, name)
        os.makedirs(root)
        records = pm_records(report_time - 26 * 3600, report_time, 1800)
        for record in records:
            if record['dateTime'] > report_time - moderate_hours * 3600:
                record['pm2_5'] = 20.0
        make_archive(root, records)
        html_root = os.path.join(root, 'html')
        config_dict = configobj.ConfigObj({
            'WEEWX_ROOT': root,
            'Station': {'location': 'Palo Alto, CA', 'latitude': '37.4',
                        'longitude': '-122.1', 'altitude': ['30', 'foot'],
                        'station_type': 'Simulator'},
            'StdArchive': {'data_binding': 'wx_binding'},
            'StdReport': {
                'SKIN_ROOT': os.path.join(cls.REPO_DIR, 'skins'),
                'HTML_ROOT': html_root,
                'AirLinkReport': {
                    'skin': 'airlink', 'enable': 'true', 'lang': lang,
                    'HTML_ROOT': html_root,
                    'Generators': {'generator_list': 'weewx.cheetahgenerator.CheetahGenerator'},
                },
            },
            'DataBindings': {'wx_binding': {
                'database': 'archive_sqlite', 'table_name': 'archive',
                'manager': 'weewx.manager.DaySummaryManager',
                'schema': 'weewx.schemas.wview_extended.schema'}},
            'Databases': {'archive_sqlite': {'database_name': 'weewx.sdb',
                                             'database_type': 'SQLite'}},
            'DatabaseTypes': {'SQLite': {'driver': 'weedb.sqlite', 'SQLITE_ROOT': root}},
        })
        stn_info = weewx.station.StationInfo(**config_dict['Station'])
        with weewx.manager.DBBinder(config_dict) as db_binder:
            record = db_binder.get_manager('wx_binding').getRecord(report_time)
        weewx.reportengine.StdReportEngine(
            config_dict, stn_info, record=record, gen_ts=report_time).run(['AirLinkReport'])
        path = os.path.join(html_root, 'index.html')
        if not os.path.exists(path):
            return ''   # the template failed; each test says so in its own terms
        with open(path, encoding='utf-8') as f:
            return f.read()

    def page(self, name: str) -> str:
        html = self.html[name]
        self.assertTrue(html, '%s: the template did not render (see the log)' % name)
        return html

    @staticmethod
    def cell_labels(html: str) -> List[str]:
        """Each strip cell's clock time, from its tooltip ("01:10: 44 AQI")."""
        cells = re.search(r'<div class="strip-cells">(.*?)</div>', html, re.S)
        assert cells, 'no strip on the page'
        return [title.split(': ')[0] for title in
                re.findall(r'<span style="background:[^;"]*;" title="([^"]*)"></span>',
                           cells.group(1))]

    @staticmethod
    def axis_labels(html: str) -> List[str]:
        axis = re.search(r'<div class="strip-axis">(.*?)</div>', html, re.S)
        assert axis, 'no strip axis on the page'
        return re.findall(r'<span>([^<]*)</span>', axis.group(1))

    def test_fall_back_keeps_the_newest_hour_and_repeats_its_label(self):
        """In the repeated hour: 24 cells, the newest ending at the report
        time, and the two cells ending at 01:10 PDT and 01:10 PST side by
        side -- the clock read 01:10 twice."""
        labels = self.cell_labels(self.page('fall'))
        self.assertEqual(len(labels), 24)
        self.assertEqual(labels[0], '03:10')
        self.assertEqual(labels[-3:], ['00:10', '01:10', '01:10'])
        self.assertEqual(self.axis_labels(self.page('fall')),
                         ['03:10', '11:10', '19:10', '01:10'])

    def test_spring_forward_has_twenty_four_cells_and_no_two_oclock(self):
        """The morning after: 24 cells, 02:05 never appears, and the axis
        reads the report time at both ends, a day apart."""
        labels = self.cell_labels(self.page('spring'))
        self.assertEqual(len(labels), 24)
        self.assertNotIn('02:05', labels)
        self.assertEqual(self.axis_labels(self.page('spring')),
                         ['10:05', '18:05', '03:05', '10:05'])

    def test_hours_above_good_counts_elapsed_hours(self):
        """The last three elapsed hours are Moderate, so three hours are
        above Good.  The clock-stepped strip, which lost the newest hour in
        the repeated hour, counted two."""
        count = re.search(r'Hours above Good</div>\s*<div class="v">([^<]*)</div>',
                          self.page('fall'))
        assert count, 'no Hours above Good tile on the page'
        self.assertEqual(count.group(1), '3')

    def test_html_lang_is_a_bare_language_tag(self):
        for name, tag in [('fall', 'en'), ('enc', 'de'), ('mod', 'de'), ('lang', 'de')]:
            with self.subTest(name):
                html_tag = re.search(r'<html lang="([^"]*)">', self.page(name))
                assert html_tag, '%s: no <html lang> on the page' % name
                self.assertEqual(html_tag.group(1), tag)


class TestNoWallClockSpans(unittest.TestCase):
    """The template builds trailing hours with past_spans() only.  $span(),
    a .series() with an aggregate_interval, and TimespanBinder.spans() all
    step the station's wall clock (weeutil's archiveSpanSpan and
    intervalgen).  Comment lines are skipped: they explain what was
    replaced, by name."""

    BANNED = ('$span(', '.series(', 'aggregate_interval', '.spans(')

    def test_no_wall_clock_spans_in_the_templates(self):
        skin_dir = os.path.join(TestSkinCategoryTable.REPO_DIR, 'skins', 'airlink')
        templates = [name for name in sorted(os.listdir(skin_dir))
                     if name.endswith(('.tmpl', '.inc'))]
        self.assertIn('index.html.tmpl', templates)
        for name in templates:
            with open(os.path.join(skin_dir, name), encoding='utf-8') as f:
                for number, line in enumerate(f, 1):
                    if line.lstrip().startswith('##'):
                        continue
                    for banned in self.BANNED:
                        self.assertNotIn(banned, line, '%s:%d' % (name, number))


if __name__ == '__main__':
    unittest.main()
