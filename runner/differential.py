"""Seeded bounded inputs. Expectations come from a separately run reference.

This tests the declared domain, not every possible input or correctness of the
reference itself. The trusted grader first checks that reference against the
authored literal checks. Mutants resolve names from their checked mirror.
"""
import hashlib
import json
import random


def generate(config, authored):
    if set(config) != {"schema_version", "seed", "generator", "domain", "samples"} or config["schema_version"] != 1:
        raise ValueError("invalid differential configuration")
    if type(config["seed"]) is not int or type(config["samples"]) is not int or not 1 <= config["samples"] <= 32:
        raise ValueError("invalid differential seed/sample count")
    rng = random.Random(config["seed"])
    domain = config["domain"]
    requests = []

    def target(name):
        matches = [c["target"] for c in authored if "module" in c["target"] and
                   (c["target"]["name"] == name or c["target"]["name"].startswith(name + "_"))]
        if not matches:
            raise ValueError("differential target absent from authored checks: " + name)
        return matches[0]

    def pick(key):
        bounds = domain[key]
        if type(bounds) is not list or len(bounds) != 2 or any(type(v) is not int for v in bounds) or bounds[0] > bounds[1]:
            raise ValueError("invalid integer domain: " + key)
        return rng.randint(*bounds)

    def add(name, args):
        requests.append({"id": f"differential-{len(requests) + 1:03}", "op": "call",
                         "target": target(name), "args": args, "kwargs": {}})

    for _ in range(config["samples"]):
        generator = config["generator"]
        if generator == "paginate":
            items = [pick("item_values") for _ in range(pick("length"))]
            per_page = pick("per_page")
            if per_page <= 0:
                raise ValueError("pagination domain must have positive page size")
            add("paginate", [items, per_page])
        elif generator == "parse_ints":
            if domain["separator"] != "," or domain["whitespace"] is not False:
                raise ValueError("unsupported parser domain")
            values = [pick("integers") for _ in range(pick("count"))]
            add("parse_ints", [",".join(str(v) for v in values)])
        elif generator == "round_half_up":
            add("round_half_up", [pick("integer_part") + rng.choice(domain["fractions"])])
        elif generator == "tax":
            items = [{"price": pick("price_cents") / 100, "qty": pick("qty")} for _ in range(pick("length"))]
            rate = rng.choice(domain["tax_rate_choices"])
            add("total", [items, rate])
            add("checkout", [items, rate])
        elif generator == "format_callers":
            value, other = pick("value_quarters") / 4, pick("value_quarters") / 4
            unit, label = rng.choice(domain["units"]), rng.choice(domain["labels"])
            calls = [("render_row", [label, value, unit]), ("render_total", [value, unit]),
                     ("render_delta", [value, other, unit]), ("report_line", [label, value, unit]),
                     ("report_footer", [value, unit]),
                     ("summarize", [[pick("value_quarters") / 4 for _ in range(pick("count"))], unit])]
            # Every caller is exercised for every sampled input, including both
            # render_delta sites. No randomly untested caller survives a seed.
            for name, args in calls:
                add(name, args)
        else:
            raise ValueError("unsupported differential generator")
    encoded = json.dumps(requests, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return requests, hashlib.sha256(encoded).hexdigest()
