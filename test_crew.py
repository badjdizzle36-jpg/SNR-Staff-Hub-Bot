from tempfile import TemporaryDirectory
import unittest

from customer_accounts import Accounts
from customer_services import CustomerServices
from delivery_orders import DeliveryStore
from group_orders import GroupOrders
from snr_core import SNRDatabase
from staff_shifts import StaffShifts


class CrewTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = SNRDatabase(tmp.name + "/diner.db")
        self.accounts = Accounts(self.db)
        self.orders = DeliveryStore(self.db)
        self.orders.configure("1", "2", "3", "Staff")
        StaffShifts(self.db).clock_in("3", "Staff", "2")
        self.wallet = CustomerServices(self.db)
        self.register("Regular")
        self.code = self.orders.crew.profile("regular")[1]

    def register(self, name, code=""):
        return self.accounts.request_access(name, "dinerx", "first_pet", "buddy", code)

    def pay(self, order_id):
        self.orders.advance(order_id, "accepted", "3", "Staff")
        self.orders.advance(order_id, "ready_for_pickup", "3", "Staff")
        self.orders.resolve(order_id, "paid", "3", "Staff")

    def order(self, name, deal, request):
        return self.orders.create_cart_authenticated(name, {deal: 1}, "", request, fulfillment_type="pickup")["id"]

    def credit(self, name):
        return [v for v in self.wallet.vouchers(name, active_only=True) if v["source"].startswith("crew:")]

    def test_first_paid_order_issues_two_credits_once(self):
        self.register("Friend", self.code.lower())
        order_id = self.order("Friend", "munch_box", "crew-first-paid")
        self.assertEqual(self.credit("Regular"), [])
        self.pay(order_id)
        self.orders.resolve(order_id, "paid", "3", "Staff")
        for name in ("Regular", "Friend"):
            self.assertEqual([credit["amount"] for credit in self.credit(name)], [50])
        self.assertEqual(self.orders.crew.counts(), {"joined":1,"paid":1,"credited":1})

    def test_small_first_order_and_paused_programme_do_not_reward(self):
        self.register("Friend", self.code)
        self.pay(self.order("Friend", "single", "crew-small-first"))
        self.pay(self.order("Friend", "munch_box", "crew-large-second"))
        self.assertEqual(self.credit("Friend"), [])
        self.register("Second", self.code)
        self.orders.crew.set_active(False, "3", "Staff")
        with self.assertRaisesRegex(ValueError, "paused"):
            self.register("Third", self.code)
        self.pay(self.order("Second", "munch_box", "crew-paused-order"))
        self.assertEqual(self.credit("Regular"), [])

    def test_group_uses_invited_customers_own_paid_share(self):
        self.register("Friend", self.code)
        self.register("Small Share", self.code)
        group = GroupOrders(self.orders)
        group.change("regular", "start", {}, False)
        group_id = group.view("regular")[0]["id"]
        for name in ("friend", "small share"):
            group.change("regular", "invite", {"group_id":group_id,"friend_key":name}, False)
            group.change(name, "join", {"group_id":group_id}, False)
        for name, deal in (("regular","mega_munch_box"),("friend","munch_box"),("small share","single")):
            group.change(name, "ready", {"group_id":group_id,"group_qty_" + deal:"1"}, False)
        order_id = group.change("regular","checkout",{"group_id":group_id,"fulfillment_type":"pickup"},False)
        self.pay(order_id)
        self.assertEqual(len(self.credit("Regular")), 1)
        self.assertEqual(len(self.credit("Friend")), 1)
        self.assertEqual(len(self.credit("Small Share")), 0)

    def test_rejects_bad_code_and_prior_customer_can_sign_up_without_it(self):
        with self.assertRaisesRegex(ValueError, "unavailable"):
            self.register("Friend", "INVALID")
        self.db.record_sale("Friend", "single", "3", "Staff")
        with self.assertRaisesRegex(ValueError, "first purchase"):
            self.register("Friend", self.code)
        self.register("Friend")
