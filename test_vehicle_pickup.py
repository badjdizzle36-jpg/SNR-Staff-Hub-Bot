from tempfile import TemporaryDirectory
import unittest

from customer_accounts import Accounts
from delivery_orders import DeliveryStore
from snr_core import SNRDatabase
from staff_shifts import StaffShifts


class VehiclePickupTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = SNRDatabase(tmp.name + "/diner.db")
        self.orders = DeliveryStore(db)
        self.orders.configure("1", "2", "3", "Staff")
        StaffShifts(db).clock_in("3", "Staff", "2")
        for name in ("Driver One", "Driver Two"):
            Accounts(db).request_access(name, "dinerx", "first_pet", "buddy")

    def order(self, name, bay=None, mode="pickup"):
        return self.orders.create_cart_authenticated(name, {"single": 1}, "602",
                                                     "vehicle-test-" + name, fulfillment_type=mode,
                                                     pickup_bay=bay)

    def test_arrival_is_private_idempotent_and_queued(self):
        order = self.order("Driver One", 1)
        self.assertEqual(order["delivery_fee"], 0)
        with self.assertRaisesRegex(ValueError, "unavailable"):
            self.orders.check_in_bay("Driver Two", order["id"], 2)
        self.orders.check_in_bay("Driver One", order["id"], 2)
        self.orders.check_in_bay("Driver One", order["id"], 1)
        self.orders.notified(order["id"], "42")
        self.assertEqual(self.orders.pending_bay_alerts()[0]["pickup_bay"], 2)
        self.orders.bay_alerted(order["id"])
        self.assertEqual(self.orders.pending_bay_alerts(), [])

    def test_bay_reopens_on_cancellation(self):
        first = self.order("Driver One", 1)
        second = self.order("Driver Two", 1)
        self.orders.check_in_bay("Driver One", first["id"], 1)
        with self.assertRaisesRegex(ValueError, "already checked in"):
            self.orders.check_in_bay("Driver Two", second["id"], 1)
        self.orders.resolve(first["id"], "cancelled", "3", "Staff")
        self.orders.check_in_bay("Driver Two", second["id"], 1)
        self.assertIsNotNone(self.orders.get(second["id"])["bay_arrived_at"])

    def test_inside_and_delivery_cannot_check_in(self):
        pickup = self.order("Driver One")
        delivery = self.order("Driver Two", 2, mode="delivery")
        for row in (pickup, delivery):
            self.assertIsNone(row["pickup_bay"])
            with self.assertRaisesRegex(ValueError, "unavailable"):
                self.orders.check_in_bay(row["customer_key"], row["id"], 1)
