from money import Price

p = Price(amount=5.0)
assert p.currency == "USD", "default currency should be USD"
assert p.to_dict() == {"amount": 5.0, "currency": "USD"}, p.to_dict()
q = Price(amount=1.0, currency="EUR")
assert q.to_dict() == {"amount": 1.0, "currency": "EUR"}, q.to_dict()

p2 = Price(amount=0.0)
assert p2.currency == "USD"
assert p2.to_dict() == {"amount": 0.0, "currency": "USD"}
p3 = Price(amount=17.25, currency="CAD")
assert p3.currency == "CAD"
assert p3.to_dict() == {"amount": 17.25, "currency": "CAD"}
p4 = Price(amount=-3.5, currency="JPY")
assert p4.to_dict() == {"amount": -3.5, "currency": "JPY"}

print("ok")
