from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from customer_accounts import Accounts
from customer_services import CustomerServices
from daily_bonus import DailyBonus, LONDON
from delivery_orders import DeliveryStore
from group_orders import GroupOrders
from snr_core import SNRDatabase


class DailyBonusTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = SNRDatabase(tmp.name + "/diner.db")
        self.orders = DeliveryStore(self.db)
        self.orders.configure("1", "2", "3", "Staff")
        self.bonus = self.orders.daily_bonus
        for name in ("Host", "Second", "Third"):
            Accounts(self.db).request_access(name, "dinerx", "first_pet", "buddy")
        clock = patch.object(DailyBonus, "now", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.now = datetime(2026, 11, 30, 19, tzinfo=LONDON)

    def order(self, name, deal, key, **options):
        return self.orders.create_cart_authenticated(name, {deal: 1}, "", key, fulfillment_type="pickup", **options)

    def pay(self, order):
        order_id = order["id"]
        self.orders.advance(order_id, "accepted", "3", "Staff")
        self.orders.advance(order_id, "ready_for_pickup", "3", "Staff")
        return self.orders.resolve(order_id, "paid", "3", "Staff")[0]

    def test_claim_limit_is_atomic_and_cancelled_order_releases_slot(self):
        self.bonus.edit(0, "Cashback Monday", "00:00-24:00", "1", "cash:50", "3", "Owner")
        revision = self.bonus.today()["revision"]

        def claim(name):
            try:
                return self.order(name, "munch_box", f"cap-attempt-{name}", bonus_offer=revision)
            except ValueError as error:
                self.assertIn("no longer available", str(error))
                return None

        with ThreadPoolExecutor(2) as workers:
            results = list(workers.map(claim, ("Host", "Second")))
        winners = [order for order in results if order]
        self.assertEqual(len(winners), 1)
        self.assertEqual(self.bonus.today()["remaining"], 0)
        winner = winners[0]
        self.orders.resolve(winner["id"], "cancelled", "3", "Staff")
        self.assertEqual(self.bonus.today()["remaining"], 1)
        paid = self.pay(self.order(winner["customer_key"], "munch_box", "cancelled-retry-key"))
        self.assertEqual(self.bonus.today(winner["customer_key"])["state"], "claimed")
        second_order = self.order(winner["customer_key"], "munch_box", "second-paid-key")
        self.assertIsNone(self.bonus.claim(second_order["id"]))
        self.bonus.hand_out(paid["id"], "2", "3", "Staff")
        with self.assertRaisesRegex(ValueError, "already been handed out"):
            self.bonus.hand_out(paid["id"], "2", "3", "Staff")

    def test_ticket_uses_original_perk_and_rejects_stale_checkout(self):
        first = self.order("Host", "munch_box", "original-bonus-order")
        revision = self.bonus.today()["revision"]
        self.bonus.edit(0, "New offer", "00:00-24:00", "15", "cash:40", "3", "Owner")
        with self.assertRaisesRegex(ValueError, "no longer available"):
            self.order("Second", "munch_box", "stale-basket-order", bonus_offer=revision)
        self.assertEqual(self.orders.summary("Second"), [])
        self.pay(first)
        self.assertEqual(self.bonus.claim(first["id"])["amount"], 50)
        with self.assertRaises(ValueError):
            self.bonus.hand_out(first["id"], "wrong-server", "3", "Staff")
        self.assertEqual(len(self.bonus.awaiting("2")), 1)

    def test_wednesday_credit_is_idempotent_and_reusable_after_cancel(self):
        self.now = self.now.replace(day=2, month=12)
        order = self.pay(self.order("Host", "mystery_box", "wednesday-order"))
        self.orders.resolve(order["id"], "paid", "3", "Staff")
        vouchers = CustomerServices(self.db).vouchers("Host", active_only=True)
        self.assertEqual(len(vouchers), 1)
        self.assertEqual(vouchers[0]["amount"], 100)
        code = vouchers[0]["voucher_code"]
        followup = self.order("Host", "single", "use-wednesday-credit", voucher_code=code)
        self.assertEqual(followup["price"], 50)
        self.orders.resolve(followup["id"], "cancelled", "3", "Staff")
        self.assertEqual(CustomerServices(self.db).vouchers("Host", active_only=True)[0]["voucher_code"], code)

    def test_sunday_credit_requires_pickup_and_sunday_purchase_must_be_pickup(self):
        self.now = self.now.replace(day=6, month=12)
        delivery = self.orders.create_cart_authenticated("Second", {"munch_box": 1}, "602", "sunday-delivery-order")
        self.assertIsNone(self.bonus.claim(delivery["id"]))
        self.pay(self.order("Host", "munch_box", "sunday-pickup-order"))
        code = CustomerServices(self.db).vouchers("Host", active_only=True)[0]["voucher_code"]
        with self.assertRaisesRegex(ValueError, "Click & Collect"):
            self.orders.create_cart_authenticated("Host", {"single": 1}, "602", "no-sunday-credit-delivery", voucher_code=code)
        pickup = self.order("Host", "single", "sunday-credit-pickup", voucher_code=code)
        self.assertEqual(pickup["price"], 75)

    def test_saturday_group_bonus_reserved_for_organiser(self):
        self.now = self.now.replace(day=5, month=12)
        group = GroupOrders(self.orders)
        group.change("host", "start", {}, False)
        group_id = group.view("host")[0]["id"]
        for customer in ("second", "third"):
            group.change("host", "invite", {"group_id": group_id, "friend_key": customer}, False)
            group.change(customer, "join", {"group_id": group_id}, False)
        for customer in ("host", "second", "third"):
            group.change(customer, "ready", {"group_id": group_id, "group_qty_munch_box": "1"}, False)
        order_id = group.change("host", "checkout", {"group_id": group_id, "fulfillment_type": "pickup",
                                                    "bonus_offer": self.bonus.today()["revision"]}, False)
        self.assertFalse(self.bonus.awaiting("2"))
        self.pay(self.orders.get(order_id))
        claim = self.bonus.awaiting("2")[0]
        self.assertEqual((claim["customer_key"], claim["amount"]), ("host", 150))

    def test_tuesday_stock_and_hours_are_configurable(self):
        self.now = self.now.replace(day=1, month=12, hour=15)
        self.assertEqual(self.bonus.today()["state"], "paused")
        self.bonus.edit(1, "Trading Card Tuesday", "16:00-22:00", "3", "pack:1", "3", "Owner")
        self.assertEqual(self.bonus.today()["state"], "upcoming")
        self.now = self.now.replace(hour=19)
        self.assertEqual(self.bonus.today()["state"], "open")
        self.now = self.now.replace(hour=22)
        self.assertEqual(self.bonus.today()["state"], "ended")
