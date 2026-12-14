"""Who owes whom. Pure functions on the trip's expenses; amounts are kept as strings ("12.50")
and worked out in whole minor units (cents, or yen for currencies without them), so splits add up
exactly and nobody's balance drifts by a rounding cent.
"""
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

# ISO 4217 currencies with no minor unit. Everything else gets two decimals (the three-decimal
# dinar currencies are rare enough on a trip that cents are fine).
ZERO_DECIMALS = {"BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "MGA", "PYG", "RWF", "UGX",
                 "UYI", "VND", "VUV", "XAF", "XOF", "XPF"}
MAX_AMOUNT = Decimal("1000000000")


def places(currency):
    return 0 if currency in ZERO_DECIMALS else 2


def to_minor(amount, currency):
    """'12.5' → 1250 (EUR) or '1200' → 1200 (JPY). Raises ValueError for anything else."""
    try:
        d = Decimal(str(amount).strip().replace(",", "."))
    except InvalidOperation as e:
        raise ValueError("That isn't an amount.") from e
    if not d.is_finite() or d <= 0 or d >= MAX_AMOUNT:
        raise ValueError("Enter an amount above zero.")
    p = places(currency)
    if d != d.quantize(Decimal(1).scaleb(-p)):
        raise ValueError(f"{currency} amounts have {p or 'no'} decimal{'' if p == 1 else 's'}.")
    return int(d.scaleb(p))


def fmt(minor, currency):
    p = places(currency)
    return str(Decimal(minor).scaleb(-p).quantize(Decimal(1).scaleb(-p)))


def split(total, people):
    """Equal shares of `total` minor units; the first people in the list take the odd units."""
    base, extra = divmod(total, len(people))
    return {p: base + (1 if i < extra else 0) for i, p in enumerate(people)}


def balances(expenses):
    """{currency: {person: minor units}}: positive = is owed money, negative = owes."""
    out = {}
    for e in expenses:
        cur = e["currency"]
        bal = out.setdefault(cur, {})
        total = to_minor(e["amount"], cur)
        bal[e["paid_by"]] = bal.get(e["paid_by"], 0) + total
        for p, share in split(total, e["split"]).items():
            bal[p] = bal.get(p, 0) - share
    return out


def settle(balance):
    """The payments that clear one currency's balances: always the biggest debtor pays the biggest
    creditor, which needs at most (people − 1) payments. [(from, to, minor units)]."""
    debt = sorted(((-v, p) for p, v in balance.items() if v < 0), reverse=True)
    cred = sorted(((v, p) for p, v in balance.items() if v > 0), reverse=True)
    debt, cred = [[v, p] for v, p in debt], [[v, p] for v, p in cred]
    out = []
    while debt and cred:
        debt.sort(key=lambda x: (-x[0], x[1]))
        cred.sort(key=lambda x: (-x[0], x[1]))
        d, c = debt[0], cred[0]
        pay = min(d[0], c[0])
        out.append((d[1], c[1], pay))
        d[0] -= pay
        c[0] -= pay
        debt = [x for x in debt if x[0] > 0]
        cred = [x for x in cred if x[0] > 0]
    return out


def convert(amount, currency, base, rates):
    """An amount string in `currency` → minor units of `base`, at rates {currency: '1 X = r base'}.
    None if there's no rate."""
    if currency == base:
        return to_minor(amount, base)
    rate = rates.get(currency)
    if rate is None:
        return None
    v = Decimal(str(amount)) * Decimal(rate)
    return int(v.scaleb(places(base)).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def summary(expenses, base=None, rates=None):
    """What the page shows: per currency the totals, balances and payments, and, when there's a
    base currency with a rate for every currency used, the same worked out all in the base."""
    per = []
    for cur, bal in sorted(balances(expenses).items()):
        spent = sum(to_minor(e["amount"], cur) for e in expenses if e["currency"] == cur)
        per.append({"currency": cur, "spent": fmt(spent, cur),
                    "balances": {p: fmt(v, cur) for p, v in bal.items() if v},
                    "payments": [{"from": f, "to": t, "amount": fmt(m, cur)} for f, t, m in settle(bal)]})
    combined, missing = None, []
    if base and expenses and len(per) > 1:
        rates = rates or {}
        missing = sorted({e["currency"] for e in expenses if e["currency"] != base and e["currency"] not in rates})
        if not missing:
            bal = {}
            for e in expenses:
                total = convert(e["amount"], e["currency"], base, rates)
                bal[e["paid_by"]] = bal.get(e["paid_by"], 0) + total
                for p, share in split(total, e["split"]).items():
                    bal[p] = bal.get(p, 0) - share
            combined = {"currency": base,
                        "balances": {p: fmt(v, base) for p, v in bal.items() if v},
                        "payments": [{"from": f, "to": t, "amount": fmt(m, base)} for f, t, m in settle(bal)]}
    return {"currencies": per, "combined": combined, "missing_rates": missing}
