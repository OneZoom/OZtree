"""
Tests for the PayPal IPN handler, default/pp_process_post

    ./web2py-run tests/unit/test_controllers_default_paypal.py

The outgoing request to PayPal is always mocked: these tests never contact PayPal.
"""
import datetime
import glob
import json
import os.path
import shutil
import tempfile
import unittest
import unittest.mock
import urllib.parse
import uuid

from applications.OZtree.tests.unit import util

from gluon import current
from gluon.http import HTTP
from gluon.storage import Storage

import applications.OZtree.controllers.default as default

import sponsorship

FORM_CT = 'application/x-www-form-urlencoded; charset=UTF-8'

# Fields compared before/after a failed IPN, to check nothing was touched
RESERVATION_FIELDS = (
    'basket_code', 'user_sponsor_name', 'user_paid', 'verified_paid', 'verified_time',
    'PP_transaction_code', 'PP_first_name', 'PP_second_name', 'PP_town', 'PP_country',
    'PP_e_mail', 'PP_house_and_street', 'PP_postcode', 'sale_time', 'sponsorship_ends',
    'sponsorship_duration_days', 'asking_price',
)


def ipn_body(**overrides):
    """
    Raw bytes of a realistic IPN body. The ordering and percent-encoding are deliberately
    not what urlencode() would produce from parsed vars, so we can check the exact
    bytes are passed back to PayPal. A value of None in overrides removes that field.
    """
    fields = [
        ('mc_gross', '5.00'),
        ('protection_eligibility', 'Eligible'),
        ('address_status', 'confirmed'),
        ('payer_id', 'UTPAYERID'),
        ('address_street', '1+Main+St'),
        ('payment_date', '10%3A11%3A12+Dec+01%2C+2026+PST'),
        ('payment_status', 'Completed'),
        ('charset', 'UTF-8'),
        ('address_zip', 'AB1+2CD'),
        ('first_name', 'Bett%C3%BF'),
        ('mc_fee', '0.40'),
        ('address_country_code', 'GB'),
        ('address_name', 'Betty+Unittest'),
        ('custom', ''),
        ('payer_status', 'verified'),
        ('address_country', 'United+Kingdom'),
        ('address_city', 'Oxford'),
        ('quantity', '1'),
        ('payer_email', 'betty%40paypal.unittest.example.com'),
        ('txn_id', 'UTTXN%s' % uuid.uuid4().hex[:12].upper()),
        ('payment_type', 'instant'),
        ('last_name', 'Unittest'),
        ('address_state', 'Oxfordshire'),
        ('receiver_email', 'mail%40onezoom.org'),
        ('business', 'mail%40onezoom.org'),
        ('txn_type', 'web_accept'),
        ('mc_currency', 'GBP'),
        ('residence_country', 'GB'),
        ('ipn_track_id', 'abc123'),
    ]
    out = []
    for k, v in fields:
        if k in overrides:
            v = overrides.pop(k)
            if v is None:
                continue
            v = urllib.parse.quote_plus(v)
        out.append('%s=%s' % (k, v))
    for k, v in overrides.items():
        out.append('%s=%s' % (k, urllib.parse.quote_plus(v)))
    return '&'.join(out).encode('ascii')


def body_var(body, name):
    """Decode a single variable from a raw IPN body"""
    return urllib.parse.parse_qs(body.decode('utf8'), keep_blank_values=True)[name][0]


def mock_paypal_response(text='VERIFIED', code=200):
    resp = unittest.mock.MagicMock()
    resp.code = code
    resp.read.return_value = text.encode('ascii')
    return resp


class ControllersDefaultPayPal(unittest.TestCase):
    def setUp(self):
        util.clear_unittest_sponsors()
        util.set_allow_sponsorship(1)
        util.set_maintenance_mins(0)
        util.set_reservation_time_limit_mins(0)
        self.tmp_dir = None
        self.used_otts = set()
        # Don't depend on (or clobber) whatever the local appconfig.ini has
        self.override_appconfig('paypal', 'business', 'mail@onezoom.org')
        self.override_appconfig('paypal', 'save_to_tmp_file_dir', None)

    def tearDown(self):
        util.clear_unittest_sponsors()
        if self.tmp_dir:
            shutil.rmtree(self.tmp_dir)
        current.db.rollback()

    # ---------- helpers

    def override_appconfig(self, section, key, val):
        """Set appconfig (section).(key) = (val) for the duration of this test"""
        myconf = current.globalenv['myconf']
        orig = (dict.get(myconf, section) or {}).get(key)
        util.set_appconfig(section, key, val)
        self.addCleanup(util.set_appconfig, section, key, orig)

    def unused_ott(self):
        """An unsponsored OTT not already used in this test"""
        ott = next(o for o in util.find_unsponsored_otts(20) if o not in self.used_otts)
        self.used_otts.add(ott)
        return ott

    def ott_reservation(self, user_paid=5.0):
        """Make a reservation in the state the legacy OTT flow leaves it before PayPal"""
        ott = self.unused_ott()
        status, _, r, _ = sponsorship.get_reservation(ott, form_reservation_code="UT::%s" % uuid.uuid4())
        self.assertEqual(status, 'available')
        r.update_record(
            user_sponsor_name="UT legacy sponsor",
            user_sponsor_kind="by",
            user_paid=user_paid,
            e_mail="legacy@unittest.example.com",
        )
        return r

    def basket_reservation(self):
        """Make a reservation in a basket, as the basket flow does before PayPal"""
        db = current.db
        basket_code = 'UT::BK%s' % uuid.uuid4()
        ott = self.unused_ott()
        status, _, r, _ = sponsorship.get_reservation(ott, form_reservation_code="UT::%s" % uuid.uuid4())
        self.assertEqual(status, 'available')
        sponsorship.reservation_add_to_basket(basket_code, r, dict(
            user_sponsor_name="UT basket sponsor",
            user_sponsor_kind="by",
            e_mail="basket@unittest.example.com",
        ))
        price_pence = db(db.ordered_leaves.ott == ott).select(db.ordered_leaves.price).first().price
        return basket_code, r, price_pence

    def get_row(self, r):
        db = current.db
        return db(db.reservations.id == r.id).select().first()

    def snapshot(self, r):
        row = self.get_row(r)
        return {k: row[k] for k in RESERVATION_FIELDS}

    def ipn(self, args, body, paypal_response=None, query_string=None, pre_request=None):
        """
        POST (body) to pp_process_post/(args), with urlopen mocked.
        Returns (output or HTTP exception, urlopen mock)
        """
        if paypal_response is None:
            paypal_response = mock_paypal_response()
        with unittest.mock.patch('urllib.request.urlopen') as urlopen:
            if isinstance(paypal_response, Exception):
                urlopen.side_effect = paypal_response
            else:
                urlopen.return_value = paypal_response
            if pre_request:
                # Allow tests to meddle with the request before the controller runs
                orig_call = default.pp_process_post

                def wrapped():
                    pre_request(default.request)
                    return orig_call()
                default.pp_process_with_hook = wrapped
                endpoint = 'pp_process_with_hook'
            else:
                endpoint = 'pp_process_post'
            try:
                out = util.call_controller(
                    default,
                    endpoint,
                    args=args,
                    method='POST',
                    content_type=FORM_CT,
                    body=body,
                    query_string=query_string,
                )
            except HTTP as e:
                out = e
            finally:
                if pre_request:
                    del default.pp_process_with_hook
        return out, urlopen

    def assertIPNFailed(self, out, urlopen=None):
        self.assertIsInstance(out, HTTP, "IPN should have failed, got %s" % out)
        self.assertEqual(out.status, 400)

    def assertSentToPayPal(self, urlopen, body):
        """The verification request must contain the exact raw bytes we received"""
        self.assertEqual(urlopen.call_count, 1)
        paypal_req = urlopen.call_args[0][0]
        self.assertEqual(paypal_req.data, b"cmd=_notify-validate&" + body)
        self.assertTrue(paypal_req.full_url.endswith('/cgi-bin/webscr'))
        self.assertIn('//ipnpb.', paypal_req.full_url)

    # ---------- Root cause

    def test_web2py_lazy_post_parsing_after_body_read(self):
        """
        Reproduce the original failure: reading request.body before web2py lazily
        parses post_vars leaves the stream at EOF, and post_vars come out empty.
        pp_read_raw_body() must not have this problem.
        """
        body = ipn_body(mc_gross='12.34')

        # Naive read, as the old pp_process_post() did
        util.call_controller(default, 'pp_process_post', args=[], method='POST', content_type=FORM_CT, body=body)
        self.assertEqual(default.request.body.read(), body)
        naive_post_vars = dict(default.request.post_vars)
        self.assertNotIn(
            'mc_gross', naive_post_vars,
            "web2py now parses post_vars after the body has been read: the original bug no longer reproduces")

        # Our helper, starting from a fresh stream
        util.call_controller(default, 'pp_process_post', args=[], method='POST', content_type=FORM_CT, body=body)
        self.assertEqual(default.pp_read_raw_body(default.request.body), body)
        self.assertEqual(default.request.post_vars.mc_gross, '12.34')
        self.assertEqual(default.request.vars.mc_gross, '12.34')

        # Our helper, when something else has already left the stream at EOF
        util.call_controller(default, 'pp_process_post', args=[], method='POST', content_type=FORM_CT, body=body)
        default.request.body.read()
        self.assertEqual(default.pp_read_raw_body(default.request.body), body)
        self.assertEqual(default.request.post_vars.mc_gross, '12.34')

    # ---------- Successful payments

    def test_ott_verified_ipn(self):
        r = self.ott_reservation()
        body = ipn_body(mc_gross='5.00')
        out, urlopen = self.ipn([str(r.OTT_ID)], body)
        self.assertNotIsInstance(out, HTTP, out)
        self.assertSentToPayPal(urlopen, body)

        row = self.get_row(r)
        self.assertEqual(row.PP_transaction_code, body_var(body, 'txn_id'))
        self.assertEqual(row.sale_time, '10:11:12 Dec 01, 2026 PST')
        self.assertEqual(float(row.verified_paid), 5.0)
        self.assertEqual(row.PP_first_name, 'Bett\u00ff')
        self.assertEqual(row.PP_second_name, 'Unittest')
        self.assertEqual(row.PP_town, 'Oxford, Oxfordshire')
        self.assertEqual(row.PP_country, 'United Kingdom')
        self.assertEqual(row.PP_e_mail, 'betty@paypal.unittest.example.com')
        self.assertIsNotNone(row.sponsorship_ends)

        # A replay of the same IPN is acknowledged (so PayPal stops retrying), but changes nothing
        before = self.snapshot(r)
        out, urlopen = self.ipn([str(r.OTT_ID)], body)
        self.assertNotIsInstance(out, HTTP, out)
        self.assertEqual(self.snapshot(r), before)

    def test_basket_verified_ipn(self):
        basket_code, r, price_pence = self.basket_reservation()
        body = ipn_body(mc_gross="%d.%02d" % divmod(price_pence, 100))
        out, urlopen = self.ipn(['basket', basket_code], body)
        self.assertNotIsInstance(out, HTTP, out)
        self.assertSentToPayPal(urlopen, body)

        row = self.get_row(r)
        self.assertEqual(row.PP_transaction_code, body_var(body, 'txn_id'))
        self.assertEqual(row.sale_time, '10:11:12 Dec 01, 2026 PST')
        self.assertEqual(row.user_paid, price_pence / 100)
        self.assertIsNotNone(row.verified_paid)
        self.assertEqual(row.PP_first_name, 'Bett\u00ff')
        self.assertEqual(row.PP_e_mail, 'betty@paypal.unittest.example.com')
        self.assertIsNotNone(row.sponsorship_ends)

        # Replaying the same IPN is accepted, but changes nothing
        before = self.snapshot(r)
        out, urlopen = self.ipn(['basket', basket_code], body)
        self.assertNotIsInstance(out, HTTP, out)
        self.assertEqual(self.snapshot(r), before)

    def test_body_already_consumed(self):
        """Even if something read the body before us, we verify & parse the full body"""
        r = self.ott_reservation()
        body = ipn_body()
        out, urlopen = self.ipn([str(r.OTT_ID)], body, pre_request=lambda req: req.body.read())
        self.assertNotIsInstance(out, HTTP, out)
        self.assertSentToPayPal(urlopen, body)
        self.assertEqual(self.get_row(r).PP_transaction_code, body_var(body, 'txn_id'))

    def test_query_string_vars_ignored(self):
        """Only variables from the verified body are used, not unverified GET params"""
        for path in ('ott', 'basket'):
            with self.subTest(path=path):
                if path == 'ott':
                    r = self.ott_reservation()
                    args, gross = [str(r.OTT_ID)], '5.00'
                else:
                    basket_code, r, price_pence = self.basket_reservation()
                    args, gross = ['basket', basket_code], "%d.%02d" % divmod(price_pence, 100)
                body = ipn_body(mc_gross=gross)
                out, urlopen = self.ipn(
                    args, body,
                    query_string='txn_id=UTFAKE&mc_gross=0.01&payment_date=never&first_name=Mallory',
                )
                self.assertNotIsInstance(out, HTTP, out)
                row = self.get_row(r)
                self.assertEqual(row.PP_transaction_code, body_var(body, 'txn_id'))
                self.assertEqual(row.sale_time, '10:11:12 Dec 01, 2026 PST')
                self.assertEqual(row.PP_first_name, 'Bett\u00ff')
                if path == 'ott':
                    self.assertEqual(float(row.verified_paid), 5.0)
                else:
                    self.assertEqual(row.user_paid, price_pence / 100)

    # ---------- Failures that must not touch the reservation

    def assert_fails_unchanged(self, body, paypal_response=None, pre_request=None, check_sent=True):
        """For both payment paths, the IPN should fail and leave the reservation alone"""
        ott_r = self.ott_reservation()
        basket_code, basket_r, _ = self.basket_reservation()
        for args, r in (([str(ott_r.OTT_ID)], ott_r), (['basket', basket_code], basket_r)):
            with self.subTest(args=args):
                before = self.snapshot(r)
                out, urlopen = self.ipn(args, body, paypal_response=paypal_response, pre_request=pre_request)
                self.assertIPNFailed(out)
                if check_sent:
                    self.assertSentToPayPal(urlopen, body)
                self.assertEqual(self.snapshot(r), before)
                self.assertIsNone(self.get_row(r).verified_paid)
                self.assertIsNone(self.get_row(r).sponsorship_ends)

    def test_missing_parsed_post_vars(self):
        """
        If no vars can be parsed (the original production symptom), fail rather
        than mark the reservation with NULL payment details
        """
        self.assert_fails_unchanged(b'')
        self.assert_fails_unchanged(b'garbage')

    def test_web2py_post_vars_not_used(self):
        """We parse the verified body ourselves, so web2py's post_vars don't matter"""
        r = self.ott_reservation()
        body = ipn_body()

        def meddle(req):
            req._post_vars = Storage(txn_id='UTFAKE', mc_gross='0.01')
        out, urlopen = self.ipn([str(r.OTT_ID)], body, pre_request=meddle)
        self.assertNotIsInstance(out, HTTP, out)
        self.assertEqual(self.get_row(r).PP_transaction_code, body_var(body, 'txn_id'))

    def test_ipn_charset(self):
        """Values are decoded using the charset PayPal declares in the IPN"""
        for charset, first_name, city in (
            ('windows-1252', 'Ren%E9e', 'K%F6ln'),
            ('UTF-8', 'Ren%C3%A9e', 'K%C3%B6ln'),
            ('ISO-8859-1', 'Ren%E9e', 'K%F6ln'),
        ):
            with self.subTest(charset):
                r = self.ott_reservation()
                # NB: ipn_body() quotes overrides, so splice raw percent-encoded values in
                body = ipn_body(charset=charset).replace(
                    b'first_name=Bett%C3%BF', b'first_name=' + first_name.encode('ascii')
                ).replace(b'address_city=Oxford', b'address_city=' + city.encode('ascii'))
                out, urlopen = self.ipn([str(r.OTT_ID)], body)
                self.assertNotIsInstance(out, HTTP, out)
                self.assertSentToPayPal(urlopen, body)
                row = self.get_row(r)
                self.assertEqual(row.PP_first_name, 'Ren\u00e9e')
                self.assertEqual(row.PP_town, 'K\u00f6ln, Oxfordshire')

    def test_parse_ipn_body(self):
        parse = default.pp_parse_ipn_body
        self.assertEqual(parse(b''), {})
        self.assertEqual(parse(b'a=1&b=&c=x+y'), dict(a='1', b='', c='x y'))
        self.assertEqual(parse(b'a=1&a=2'), dict(a=['1', '2']))
        # No charset, or an unknown one: UTF-8
        self.assertEqual(parse(b'n=Ren%C3%A9e'), dict(n='Ren\u00e9e'))
        self.assertEqual(parse(b'charset=nonsense&n=Ren%C3%A9e')['n'], 'Ren\u00e9e')
        # Undecodable bytes don't raise
        self.assertEqual(parse(b'charset=UTF-8&n=Ren%E9e')['n'], 'Ren\ufffde')

    def test_missing_or_invalid_fields(self):
        cases = dict(
            no_txn_id=dict(txn_id=None),
            empty_txn_id=dict(txn_id=''),
            blank_txn_id=dict(txn_id='   '),
            no_payment_date=dict(payment_date=None),
            empty_payment_date=dict(payment_date=''),
            no_mc_gross=dict(mc_gross=None),
            empty_mc_gross=dict(mc_gross=''),
            text_mc_gross=dict(mc_gross='five pounds'),
            zero_mc_gross=dict(mc_gross='0.00'),
            negative_mc_gross=dict(mc_gross='-5.00'),
            nan_mc_gross=dict(mc_gross='NaN'),
            inf_mc_gross=dict(mc_gross='Infinity'),
        )
        for name, overrides in cases.items():
            with self.subTest(name):
                self.assert_fails_unchanged(ipn_body(**overrides))

    def test_repeated_txn_id(self):
        """A txn_id given twice parses as a list, which isn't a valid txn_id"""
        body = ipn_body() + b'&txn_id=UTSECONDTXN'
        self.assert_fails_unchanged(body)

    def test_paypal_invalid(self):
        self.assert_fails_unchanged(ipn_body(), paypal_response=mock_paypal_response('INVALID'))

    def test_paypal_bad_status_code(self):
        self.assert_fails_unchanged(ipn_body(), paypal_response=mock_paypal_response('VERIFIED', code=500))

    def test_paypal_verification_exception(self):
        self.assert_fails_unchanged(ipn_body(), paypal_response=OSError("UT: PayPal unreachable"))

    def test_no_args(self):
        out, urlopen = self.ipn([], ipn_body())
        self.assertEqual(out, {})
        self.assertEqual(urlopen.call_count, 0)

    # ---------- Debug files

    def debug_files(self):
        return sorted(glob.glob(os.path.join(self.tmp_dir, '*.json')))

    def test_debug_file(self):
        self.tmp_dir = tempfile.mkdtemp()
        self.override_appconfig('paypal', 'save_to_tmp_file_dir', self.tmp_dir)

        # Success
        r = self.ott_reservation()
        body = ipn_body()
        out, urlopen = self.ipn([str(r.OTT_ID)], body, query_string='extra=UTGET')
        self.assertNotIsInstance(out, HTTP, out)
        files = self.debug_files()
        self.assertEqual(len(files), 1)
        self.assertTrue(os.path.basename(files[0]).startswith('PP_'))
        self.assertFalse(os.path.basename(files[0]).startswith('PP_ERROR_'))
        with open(files[0]) as f:
            debug = json.load(f)
        self.assertEqual(debug['__request_body'], body.decode('ascii'))
        self.assertEqual(debug['txn_id'], body_var(body, 'txn_id'))
        self.assertEqual(debug['mc_gross'], '5.00')
        self.assertEqual(debug['__get_vars'], dict(extra='UTGET'))
        self.assertNotIn('__oz_error', debug)
        os.remove(files[0])

        # Failure
        r = self.ott_reservation()
        body = ipn_body(txn_id=None)
        out, urlopen = self.ipn([str(r.OTT_ID)], body)
        self.assertIPNFailed(out)
        files = self.debug_files()
        self.assertEqual(len(files), 1)
        self.assertTrue(os.path.basename(files[0]).startswith('PP_ERROR_'))
        with open(files[0]) as f:
            debug = json.load(f)
        self.assertEqual(debug['__request_body'], body.decode('ascii'))
        self.assertIn('txn_id', debug['__oz_error'])
        self.assertTrue(len(debug['__oz_traceback']) > 0)

    def test_debug_file_failure_doesnt_change_outcome(self):
        # Point the debug dir at a file, so makedirs/open fail
        self.tmp_dir = tempfile.mkdtemp()
        not_a_dir = os.path.join(self.tmp_dir, 'file')
        open(not_a_dir, 'w').close()
        self.override_appconfig('paypal', 'save_to_tmp_file_dir', not_a_dir)

        r = self.ott_reservation()
        body = ipn_body()
        out, urlopen = self.ipn([str(r.OTT_ID)], body)
        self.assertNotIsInstance(out, HTTP, out)
        self.assertEqual(self.get_row(r).PP_transaction_code, body_var(body, 'txn_id'))

    # ---------- Receiver / currency / status / amount checks

    def test_wrong_receiver(self):
        """A payment to someone else's PayPal account, with notify_url pointing at us"""
        for name, overrides in dict(
            both_wrong=dict(receiver_email='attacker@example.com', business='attacker@example.com'),
            no_receiver=dict(receiver_email=None, business=None),
            lookalike=dict(receiver_email='mail@onezoom.org.example.com', business='xmail@onezoom.org'),
        ).items():
            with self.subTest(name):
                self.assert_fails_unchanged(ipn_body(**overrides))

    def test_receiver_matching(self):
        """Either receiver_email or business may match, case-insensitively"""
        for name, overrides in dict(
            business_only=dict(receiver_email='primary@onezoom.example.com'),
            receiver_only=dict(business='secondary@onezoom.example.com'),
            case=dict(receiver_email='Mail@OneZoom.org', business=None),
        ).items():
            with self.subTest(name):
                r = self.ott_reservation()
                body = ipn_body(**overrides)
                out, urlopen = self.ipn([str(r.OTT_ID)], body)
                self.assertNotIsInstance(out, HTTP, out)
                self.assertEqual(self.get_row(r).PP_transaction_code, body_var(body, 'txn_id'))

    def test_configured_business(self):
        self.assertEqual(default.get_paypal_business(), 'mail@onezoom.org')
        self.override_appconfig('paypal', 'business', 'sandbox-merchant@onezoom.example.com')
        self.assertEqual(default.get_paypal_business(), 'sandbox-merchant@onezoom.example.com')
        # The default address is now rejected...
        self.assert_fails_unchanged(ipn_body())
        # ... and the configured one accepted
        r = self.ott_reservation()
        body = ipn_body(receiver_email='sandbox-merchant@onezoom.example.com', business=None)
        out, urlopen = self.ipn([str(r.OTT_ID)], body)
        self.assertNotIsInstance(out, HTTP, out)

    def test_default_business(self):
        """With no paypal.business configured, we default to mail@onezoom.org"""
        self.override_appconfig('paypal', 'business', None)
        self.assertEqual(default.get_paypal_business(), 'mail@onezoom.org')

    def test_wrong_currency(self):
        for currency in ('USD', 'JPY', '', None):
            with self.subTest(currency):
                self.assert_fails_unchanged(ipn_body(mc_currency=currency))
        # Even for IPNs we'd otherwise acknowledge without recording
        for status in ('Pending', 'Refunded'):
            with self.subTest(status):
                self.assert_fails_unchanged(ipn_body(mc_currency='USD', payment_status=status))

    def test_non_payment_status_ignored(self):
        """
        Refunds, reversals etc. are acknowledged (so PayPal doesn't retry them) but not recorded
        """
        self.tmp_dir = tempfile.mkdtemp()
        self.override_appconfig('paypal', 'save_to_tmp_file_dir', self.tmp_dir)
        for name, overrides in dict(
            refunded=dict(payment_status='Refunded', mc_gross='-5.00'),
            reversed=dict(payment_status='Reversed', mc_gross='-5.00'),
            denied=dict(payment_status='Denied'),
            failed=dict(payment_status='Failed'),
            no_status=dict(payment_status=None),
        ).items():
            with self.subTest(name):
                ott_r = self.ott_reservation()
                basket_code, basket_r, _ = self.basket_reservation()
                for args, r in (([str(ott_r.OTT_ID)], ott_r), (['basket', basket_code], basket_r)):
                    before = self.snapshot(r)
                    out, urlopen = self.ipn(args, ipn_body(**overrides))
                    self.assertNotIsInstance(out, HTTP, out)
                    self.assertEqual(self.snapshot(r), before)
                files = self.debug_files()
                self.assertEqual(len(files), 2)
                for f in files:
                    self.assertTrue(os.path.basename(f).startswith('PP_IGNORED_'), f)
                    with open(f) as fh:
                        self.assertIn('payment_status', json.load(fh)['__oz_ignored'])
                    os.remove(f)

    def test_pending_then_completed(self):
        """
        A Pending payment (e.g. an eCheck) is recorded straight away, so the reservation
        can't expire while it clears. The later Completed IPN is acknowledged as a repeat.
        """
        ott_r = self.ott_reservation()
        basket_code, basket_r, price_pence = self.basket_reservation()
        for args, r, gross in (
            ([str(ott_r.OTT_ID)], ott_r, '5.00'),
            (['basket', basket_code], basket_r, "%d.%02d" % divmod(price_pence, 100)),
        ):
            with self.subTest(args=args):
                txn_id = 'UTTXNPENDING%s' % uuid.uuid4().hex[:8]
                out, urlopen = self.ipn(args, ipn_body(
                    txn_id=txn_id, mc_gross=gross, payment_status='Pending', pending_reason='echeck'))
                self.assertNotIsInstance(out, HTTP, out)
                self.assertEqual(self.get_row(r).PP_transaction_code, txn_id)
                self.assertIsNotNone(self.get_row(r).verified_paid)

                before = self.snapshot(r)
                out, urlopen = self.ipn(args, ipn_body(txn_id=txn_id, mc_gross=gross))
                self.assertNotIsInstance(out, HTTP, out)
                self.assertEqual(self.snapshot(r), before)

    def test_ott_underpayment(self):
        """The legacy OTT path must check the amount paid against the amount pledged"""
        r = self.ott_reservation(user_paid=10.0)
        for gross in ('5.00', '9.99'):
            with self.subTest(gross):
                before = self.snapshot(r)
                out, urlopen = self.ipn([str(r.OTT_ID)], ipn_body(mc_gross=gross))
                self.assertIPNFailed(out)
                self.assertEqual(self.snapshot(r), before)
        body = ipn_body(mc_gross='10.00')
        out, urlopen = self.ipn([str(r.OTT_ID)], body)
        self.assertNotIsInstance(out, HTTP, out)
        self.assertEqual(float(self.get_row(r).verified_paid), 10.0)

    def test_ott_unrounded_pledge(self):
        """
        A pledge with >2 decimal places (possible via a crafted POST) is checked against
        the amount sponsor_pay() actually asked PayPal for, not a differently-rounded one
        """
        for user_paid in (5.055, 10.005, 7.125, 6.999):
            with self.subTest(user_paid):
                r = self.ott_reservation(user_paid=user_paid)
                asked = default.pp_amount_str(user_paid)
                body = ipn_body(mc_gross=asked)
                out, urlopen = self.ipn([str(r.OTT_ID)], body)
                self.assertNotIsInstance(out, HTTP, out)
                self.assertEqual(self.get_row(r).PP_transaction_code, body_var(body, 'txn_id'))

    def test_ott_pledge_changed_during_ipn(self):
        """
        If the reservation is re-pledged between the amount check and the update,
        the update must not apply the payment to the new pledge
        """
        db = current.db
        r = self.ott_reservation(user_paid=5.0)
        orig_amount_str = default.pp_amount_str

        def repledge(pounds):
            # Called by the OTT path just after reading the pledge, before updating
            db(db.reservations.id == r.id).update(
                user_paid=50.0,
                user_sponsor_name="UT someone else",
                reserve_time=current.request.now + datetime.timedelta(seconds=10),
            )
            return orig_amount_str(pounds)

        with unittest.mock.patch.object(default, 'pp_amount_str', side_effect=repledge):
            out, urlopen = self.ipn([str(r.OTT_ID)], ipn_body(mc_gross='5.00'))
        self.assertIPNFailed(out)
        row = self.get_row(r)
        self.assertIsNone(row.PP_transaction_code)
        self.assertIsNone(row.verified_paid)

    def test_amount_helpers(self):
        self.assertEqual(default.pp_amount_str(5), '5.00')
        self.assertEqual(default.pp_amount_str(4.35), '4.35')
        self.assertEqual(default.pp_to_pence('4.35'), 435)
        self.assertEqual(default.pp_to_pence('1234.5'), 123450)
        self.assertEqual(default.pp_to_pence(default.pp_amount_str(5.055)), 505)

    def test_ott_overpayment(self):
        r = self.ott_reservation(user_paid=10.0)
        out, urlopen = self.ipn([str(r.OTT_ID)], ipn_body(mc_gross='12.50'))
        self.assertNotIsInstance(out, HTTP, out)
        self.assertEqual(float(self.get_row(r).verified_paid), 12.5)

    def test_ott_no_reservation(self):
        r = self.ott_reservation()
        r.update_record(user_sponsor_name=None)
        before = self.snapshot(r)
        out, urlopen = self.ipn([str(r.OTT_ID)], ipn_body())
        self.assertIPNFailed(out)
        self.assertEqual(self.snapshot(r), before)

    # ---------- Payment field parsing

    def test_payment_details(self):
        ok = dict(receiver_email='mail@onezoom.org', payment_status='Completed', mc_currency='GBP')
        details = default.pp_ipn_payment_details(Storage(txn_id=' T1 ', payment_date='d', mc_gross='4.35', **ok))
        self.assertEqual(details, dict(txn_id='T1', payment_date='d', mc_gross=4.35, mc_gross_pence=435))
        details = default.pp_ipn_payment_details(Storage(txn_id='T1', payment_date='d', mc_gross='1234.5', **ok))
        self.assertEqual(details['mc_gross_pence'], 123450)
        with self.assertRaisesRegex(ValueError, 'No POST variables'):
            default.pp_ipn_payment_details(Storage())


if __name__ == '__main__':
    import sys

    if current.globalenv['is_testing'] != True:
        raise RuntimeError("Do not run tests in production environments, ensure is_testing = true")
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ControllersDefaultPayPal)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        sys.exit(1)
