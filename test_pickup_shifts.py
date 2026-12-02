from tempfile import TemporaryDirectory
import unittest

from customer_accounts import Accounts
from delivery_orders import DeliveryStore
from group_orders import GroupOrders
from snr_core import SNRDatabase
from staff_shifts import StaffShifts


class PickupShiftTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = SNRDatabase(tmp.name + "/diner.db")
        self.orders = DeliveryStore(self.db)
        self.shifts = StaffShifts(self.db)
        self.orders.configure("1", "2", "3", "Staff")
        for name in ("Pickup Tester", "Friend Tester"):
            Accounts(self.db).request_access(name, "dinerx", "first_pet", "buddy")

    def pickup(self, key, **options):
        return self.orders.create_cart_authenticated("Pickup Tester", {"single": 1}, "", key,
                                                     fulfillment_type="pickup", **options)

    def test_last_clock_off_blocks_new_pickup_and_clock_in_reopens_it(self):
        self.shifts.clock_in("9", "Other server", "99")
        with self.assertRaisesRegex(ValueError, "No staff are currently clocked in"):
            self.pickup("unavailable-pickup")
        self.shifts.clock_in("3", "Staff", "2")
        self.shifts.clock_in("4", "Another staff member", "2")
        self.shifts.clock_out("3")
        row = self.pickup("other-staff-on-duty")
        self.orders.resolve(row["id"], "cancelled", "3", "Staff")
        self.shifts.clock_out("4")
        with self.assertRaisesRegex(ValueError, "No staff are currently clocked in"):
            self.pickup("last-staff-off", pickup_bay=2)
        self.shifts.clock_in("3", "Staff", "2")
        self.assertEqual(self.pickup("reopened-bay-pickup", pickup_bay=2)["pickup_bay"], 2)

    def test_existing_pickup_and_checkin_still_work_after_clock_off(self):
        self.shifts.clock_in("3", "Staff", "2")
        row = self.pickup("existing-pickup", pickup_bay=1)
        self.shifts.clock_out("3")
        self.assertEqual(self.pickup("existing-pickup", pickup_bay=1)["id"], row["id"])
        self.orders.check_in_bay("Pickup Tester", row["id"], 1)
        self.assertTrue(self.orders.get(row["id"])["bay_arrived_at"])

    def test_group_checkout_cannot_bypass_staff_check(self):
        group = GroupOrders(self.orders)
        group.change("pickup tester", "start", {}, False)
        group_id = group.view("pickup tester")[0]["id"]
        group.change("pickup tester", "invite", {"group_id": group_id, "friend_key": "friend tester"}, False)
        group.change("friend tester", "join", {"group_id": group_id}, False)
        for name in ("pickup tester", "friend tester"):
            group.change(name, "ready", {"group_id": group_id, "group_qty_twin": "1"}, False)
        checkout = {"group_id": group_id, "fulfillment_type": "pickup", "pickup_bay": "1"}
        with self.assertRaisesRegex(ValueError, "No staff are currently clocked in"):
            group.change("pickup tester", "checkout", checkout, False)
        self.assertEqual(self.orders.summary("pickup tester"), [])
        self.shifts.clock_in("3", "Staff", "2")
        order_id = group.change("pickup tester", "checkout", checkout, True)
        self.assertEqual(self.orders.get(order_id)["pickup_bay"], 1)
