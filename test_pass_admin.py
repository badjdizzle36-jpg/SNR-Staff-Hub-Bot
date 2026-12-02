from tempfile import TemporaryDirectory
import unittest

from customer_accounts import Accounts
from customer_services import CustomerServices
import diner_pass
from delivery_orders import DeliveryStore
from snr_core import SNRDatabase
from staff_shifts import StaffShifts


class PassAdminTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = SNRDatabase(tmp.name + "/db")
        self.orders = DeliveryStore(self.db)
        self.orders.configure("1", "2", "3", "Staff")
        StaffShifts(self.db).clock_in("3", "Staff", "2")
        Accounts(self.db).request_access("Pass Tester", "dinerx", "first_pet", "buddy")
        with self.db.connect() as conn:
            conn.execute("UPDATE customers SET loyalty_points=14 WHERE customer_key='pass tester'")

    def exchange(self, nonce="a" * 32, cost=4):
        self.orders.exchange_pass_point_balance("Pass Tester", nonce, cost)

    def test_conversion_keeps_leftover_points_and_is_idempotent(self):
        self.exchange()
        self.exchange()
        self.assertEqual(self.orders.diner_pass_status("Pass Tester")["stamps"], 1)
        self.assertEqual(self.db.get_customer("Pass Tester")["loyalty_points"], 10)

    def test_placed_order_keeps_its_reward_after_an_edit(self):
        self.exchange()
        row = self.orders.create_cart_authenticated("Pass Tester", {"single": 1}, "", "pass-order-123",
                                                     fulfillment_type="pickup", diner_pass_reward=1)
        with self.db.connect() as conn:
            diner_pass.save_reward(conn, 1, "Cookie", "Free cookie", "One large cookie", "dessert")
        self.assertEqual(diner_pass.order_reward(self.orders.get(row["id"])).contents, "Fries")
        state = self.orders.diner_pass_status("Pass Tester")
        self.assertEqual(diner_pass.reward_at(1, state["tiers"]).contents, "One large cookie")
        with self.assertRaisesRegex(ValueError, "current order"):
            self.exchange("b" * 32)

    def test_exchange_protects_pending_legacy_rewards_and_checks_rate(self):
        support = CustomerServices(self.db)
        support.request_reward("Pass Tester", "FREE_BURGER", "pending-legacy-test")
        self.exchange()
        self.exchange("b" * 32)
        with self.assertRaisesRegex(ValueError, "available points"):
            self.exchange("c" * 32)
        with self.db.connect() as conn:
            conn.execute("UPDATE diner_pass_settings SET point_cost=5")
        with self.assertRaisesRegex(ValueError, "rate changed"):
            self.exchange("d" * 32)
