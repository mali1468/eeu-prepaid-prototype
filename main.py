import os
os.environ["EEU_DB"] = "test_eeu.db"
if os.path.exists("test_eeu.db"):
    os.remove("test_eeu.db")

from fastapi.testclient import TestClient
import main

c = TestClient(main.app)

o = c.post("/api/orders", json={"meter_no": "12345678911", "amount": 500}).json()
print("order:", o)
pay = c.post("/api/checkout", json={"order_id": o["order_id"],
                                    "phone": "0955500000", "pin": "1234"}).json()
print("checkout:", pay)
tok = pay["token"]
print("right token:", c.post("/api/meter/12345678911/load", json={"token": tok}).json())
print("same token again:", c.post("/api/meter/12345678911/load", json={"token": tok}).json())

o2 = c.post("/api/orders", json={"meter_no": "12345678911", "amount": 100}).json()
print("failed pay:", c.post("/api/checkout", json={"order_id": o2["order_id"],
      "phone": "0955500000", "pin": "0000"}).json())

o3 = c.post("/api/orders", json={"meter_no": "12345678911", "amount": 50}).json()
r = c.post("/api/payments/callback", json={"order_id": o3["order_id"],
           "status": "SUCCESS", "signature": "fake"})
print("forged callback:", r.status_code)
print("unknown meter:", c.post("/api/orders", json={"meter_no": "99999999999", "amount": 100}).status_code)
