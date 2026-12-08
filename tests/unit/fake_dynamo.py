"""An in-memory DynamoDB table for tests, faithful where it matters to the booking engine.

* Each call is atomic (one lock per table), like single-item operations in DynamoDB.
* ConditionExpression and UpdateExpression are really parsed and evaluated (a small interpreter for
  the subset MediSlot uses), so a wrong expression fails here, not only in AWS.
* Like DynamoDB it REJECTS: attribute names written without a #alias, placeholders that are not
  supplied, and supplied placeholders that the expression does not use.
* A failed condition raises an error whose response code is ConditionalCheckFailedException.
* Document paths in SET / REMOVE ("#map.#key") are supported; like DynamoDB, writing or removing below a map
  that does not exist is refused (ValidationException), after the condition has been evaluated.
* transact_write_items (Put / Update / Delete / ConditionCheck) is all-or-nothing: every condition is checked
  first and, if one is false, NOTHING is written and TransactionCanceledException carries one reason per item.
* hooks: `on_get` is called after every get_item returns (tests use it to line threads up so that
  many bookings really read the same version before any of them writes).
"""

import re
import threading
from types import SimpleNamespace

MISSING = object()


class FakeClientError(Exception):
    def __init__(self, code, message=""):
        super().__init__(f"{code}: {message}")
        self.response = {"Error": {"Code": code, "Message": message}}


class ExpressionError(FakeClientError):
    def __init__(self, message):
        super().__init__("ValidationException", message)


_TOKEN = re.compile(r"\s*(<=|>=|<>|=|<|>|\(|\)|,|\.|\+|-|#[A-Za-z_][\w]*|:[A-Za-z_][\w]*|[A-Za-z_][\w]*)")


def _parent_map(base, path):
    node = base
    for part in path[:-1]:
        node = node.get(part) if isinstance(node, dict) else None
        if not isinstance(node, dict):
            raise ExpressionError("The document path provided in the update expression is invalid for update")
    return node


def _apply(base, changes, removes):
    """Apply SET and REMOVE document paths to a copy of an item (nested maps are copied first)."""
    for path, value in changes.items():
        _parent_map(base, path)[path[-1]] = value
    for path in removes:
        _parent_map(base, path).pop(path[-1], None)
    return base


def _deep(item):
    return {k: (_deep(v) if isinstance(v, dict) else v) for k, v in item.items()}


def _tokens(text):
    pos, out = 0, []
    while pos < len(text):
        if text[pos:].strip() == "":
            break
        m = _TOKEN.match(text, pos)
        if not m:
            raise ExpressionError(f"cannot parse expression near {text[pos:pos + 12]!r}")
        out.append(m.group(1))
        pos = m.end()
    return out


class _Parser:
    FUNCTIONS = {"attribute_not_exists", "attribute_exists", "if_not_exists"}

    def __init__(self, text, names, values, item):
        self.t, self.i = _tokens(text), 0
        self.names, self.values, self.item = names or {}, values or {}, item
        self.used_names, self.used_values = set(), set()

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else None

    def take(self, expected=None):
        tok = self.peek()
        if tok is None or (expected and tok.upper() != expected.upper()):
            raise ExpressionError(f"expected {expected!r} but found {tok!r}")
        self.i += 1
        return tok

    def attr(self, tok):
        if not tok.startswith("#"):
            raise ExpressionError(f"attribute name {tok!r} must use an ExpressionAttributeNames alias (#name)")
        if tok not in self.names:
            raise ExpressionError(f"ExpressionAttributeNames has no value for {tok}")
        self.used_names.add(tok)
        return self.names[tok]

    def operand(self):
        tok = self.take()
        if tok.startswith(":"):
            if tok not in self.values:
                raise ExpressionError(f"ExpressionAttributeValues has no value for {tok}")
            self.used_values.add(tok)
            return self.values[tok]
        if tok.lower() == "if_not_exists":
            self.take("(")
            name = self.attr(self.take())
            self.take(",")
            default = self.operand()
            self.take(")")
            current = self.item.get(name, MISSING) if self.item is not None else MISSING
            return default if current is MISSING else current
        name = self.attr(tok)
        return self.item.get(name, MISSING) if self.item is not None else MISSING

    # ---- conditions
    def condition(self):
        result = self.term()
        while (self.peek() or "").upper() == "OR":
            self.take()
            right = self.term()
            result = result or right
        return result

    def term(self):
        result = self.factor()
        while (self.peek() or "").upper() == "AND":
            self.take()
            right = self.factor()
            result = result and right
        return result

    def factor(self):
        tok = self.peek()
        if tok == "(":
            self.take()
            value = self.condition()
            self.take(")")
            return value
        if tok in ("attribute_not_exists", "attribute_exists"):
            self.take()
            self.take("(")
            name = self.attr(self.take())
            self.take(")")
            exists = self.item is not None and name in self.item
            return (not exists) if tok == "attribute_not_exists" else exists
        left = self.operand()
        op = self.take()
        if op not in ("=", "<>", "<", "<=", ">", ">="):
            raise ExpressionError(f"unsupported operator {op!r}")
        right = self.operand()
        if left is MISSING or right is MISSING:
            return op == "<>" and (left is not right)
        return {"=": left == right, "<>": left != right, "<": left < right, "<=": left <= right,
                ">": left > right, ">=": left >= right}[op]

    # ---- update
    def path(self):
        parts = [self.attr(self.take())]
        while self.peek() == ".":
            self.take()
            parts.append(self.attr(self.take()))
        return tuple(parts)

    def update(self):
        self.take("SET")
        changes, self.removes = {}, []
        while True:
            name = self.path()
            self.take("=")
            value = self.operand()
            while self.peek() in ("+", "-"):
                op = self.take()
                other = self.operand()
                if value is MISSING or other is MISSING:
                    raise ExpressionError("The provided expression refers to an attribute that does not exist")
                value = value + other if op == "+" else value - other
            if value is MISSING:
                raise ExpressionError("The provided expression refers to an attribute that does not exist")
            changes[name] = value
            if self.peek() == ",":
                self.take()
                continue
            break
        if (self.peek() or "").upper() == "REMOVE":
            self.take()
            while True:
                self.removes.append(self.path())
                if self.peek() != ",":
                    break
                self.take()
        if self.peek() is not None:
            raise ExpressionError(f"unexpected {self.peek()!r}")
        for name in self.removes:
            if any(name[:len(other)] == other or other[:len(name)] == name for other in changes):
                raise ExpressionError(f"Two document paths overlap with each other: {'.'.join(name)}")
        return changes

    def finish(self, names, values):
        if set(names or {}) != self.used_names:
            raise ExpressionError("ExpressionAttributeNames contains unused or missing names")
        if set(values or {}) != self.used_values:
            raise ExpressionError("ExpressionAttributeValues contains unused or missing values")


class FakeTable:
    """One table. `key` is the partition key; `range_key` (optional) makes the primary key composite and
    `indexes` maps an index name to (partition attribute, sort attribute) for query(). `page_size` makes
    query() return LastEvaluatedKey after that many items, so callers that forget to loop are caught."""

    def __init__(self, key, on_get=None, range_key=None, indexes=None, page_size=None, name=None):
        self.key, self.range_key, self.indexes, self.page_size = key, range_key, dict(indexes or {}), page_size
        self.items, self.lock, self.on_get = {}, threading.Lock(), on_get
        self.calls = []
        # Like a boto3 Table resource: `.name`, and `.meta.client` for the table-level (transaction) API.
        self.name = name or f"table-{id(self)}"
        self.meta = SimpleNamespace(client=self)

    def _pk(self, source):
        return (source[self.key], source[self.range_key]) if self.range_key else source[self.key]

    def _check(self, expression, names, values, item):
        if not expression:
            return
        parser = _Parser(expression, names, values, item)
        ok = parser.condition()
        if parser.peek() is not None:
            raise ExpressionError(f"unexpected {parser.peek()!r}")
        return ok, parser

    def get_item(self, Key, ConsistentRead=False):
        with self.lock:
            item = self.items.get(self._pk(Key))
            copy = dict(item) if item else None
        if self.on_get:
            self.on_get()
        return {"Item": copy} if copy else {}

    def put_item(self, Item, ConditionExpression=None, ExpressionAttributeNames=None, ExpressionAttributeValues=None):
        with self.lock:
            self.calls.append("put")
            current = self.items.get(self._pk(Item))
            if ConditionExpression:
                ok, parser = self._check(ConditionExpression, ExpressionAttributeNames, ExpressionAttributeValues, current)
                parser.finish(ExpressionAttributeNames, ExpressionAttributeValues)
                if not ok:
                    raise FakeClientError("ConditionalCheckFailedException", "The conditional request failed")
            elif ExpressionAttributeNames or ExpressionAttributeValues:
                raise ExpressionError("placeholders supplied without an expression")
            self.items[self._pk(Item)] = dict(Item)
        return {}

    def update_item(self, Key, UpdateExpression, ConditionExpression=None, ExpressionAttributeNames=None,
                    ExpressionAttributeValues=None):
        with self.lock:
            self.calls.append("update")
            current = self.items.get(self._pk(Key))
            used_n, used_v = set(), set()
            if ConditionExpression:
                ok, parser = self._check(ConditionExpression, ExpressionAttributeNames, ExpressionAttributeValues, current)
                used_n |= parser.used_names
                used_v |= parser.used_values
                if not ok:
                    # DynamoDB validates the whole request before evaluating the condition.
                    if current is not None:
                        _Parser(UpdateExpression, ExpressionAttributeNames, ExpressionAttributeValues, current).update()
                    raise FakeClientError("ConditionalCheckFailedException", "The conditional request failed")
            base = _deep(current) if current is not None else dict(Key)
            up = _Parser(UpdateExpression, ExpressionAttributeNames, ExpressionAttributeValues, base)
            changes = up.update()
            used_n |= up.used_names
            used_v |= up.used_values
            if set(ExpressionAttributeNames or {}) != used_n or set(ExpressionAttributeValues or {}) != used_v:
                raise ExpressionError("ExpressionAttributeNames/Values contain unused entries")
            self.items[self._pk(Key)] = _apply(base, changes, up.removes)
        return {}

    def scan(self, ExclusiveStartKey=None, **kwargs):
        """Every item (no filter support: callers filter in Python)."""
        with self.lock:
            self.calls.append("scan")
            return {"Items": [_deep(i) for i in self.items.values()]}

    def delete_item(self, Key, ConditionExpression=None, ExpressionAttributeNames=None, ExpressionAttributeValues=None):
        with self.lock:
            current = self.items.get(self._pk(Key))
            if ConditionExpression:
                ok, parser = self._check(ConditionExpression, ExpressionAttributeNames, ExpressionAttributeValues, current)
                parser.finish(ExpressionAttributeNames, ExpressionAttributeValues)
                if not ok:
                    raise FakeClientError("ConditionalCheckFailedException", "The conditional request failed")
            self.items.pop(self._pk(Key), None)
        return {}

    # ------------------------------------------------------------------ transactions
    def transact_write_items(self, TransactItems):
        """All-or-nothing writes on THIS table (the tests keep each transaction inside one table)."""
        if not 1 <= len(TransactItems) <= 100:
            raise ExpressionError("a transaction needs between 1 and 100 items")
        with self.lock:
            self.calls.append("transact")
            plans, touched = [], set()
            for op in TransactItems:
                (kind, p), = op.items()
                if p["TableName"] != self.name:
                    raise ExpressionError(f"unknown table {p['TableName']}")
                source = p["Item"] if kind == "Put" else p["Key"]
                pk = self._pk(source)
                if pk in touched:
                    raise ExpressionError("Transaction request cannot include multiple operations on one item")
                touched.add(pk)
                current = self.items.get(pk)
                names, values = p.get("ExpressionAttributeNames"), p.get("ExpressionAttributeValues")
                used_n, used_v, ok = set(), set(), True
                if p.get("ConditionExpression"):
                    ok, parser = self._check(p["ConditionExpression"], names, values, current)
                    used_n |= parser.used_names
                    used_v |= parser.used_values
                changes, removes = {}, []
                if kind == "Update" and (ok or current is not None):
                    # like DynamoDB: a false condition on a MISSING item is reported as a cancelled condition,
                    # the update expression (which may refer to attributes that are not there) is not evaluated
                    base = dict(current) if current is not None else dict(p["Key"])
                    up = _Parser(p["UpdateExpression"], names, values, base)
                    changes, removes = up.update(), up.removes
                    used_n |= up.used_names
                    used_v |= up.used_values
                elif kind == "Update":
                    used_n |= set(names or {})
                    used_v |= set(values or {})
                if (names or values or p.get("ConditionExpression") or kind == "Update") and (
                        set(names or {}) != used_n or set(values or {}) != used_v):
                    raise ExpressionError("ExpressionAttributeNames/Values contain unused entries")
                plans.append((kind, pk, p, current, ok, changes, removes))
            reasons = [{"Code": "None" if plan[4] else "ConditionalCheckFailed"} for plan in plans]
            if not all(plan[4] for plan in plans):
                error = FakeClientError("TransactionCanceledException", "Transaction cancelled, please refer cancellation reasons")
                error.response["CancellationReasons"] = reasons
                raise error
            writes = []
            for kind, pk, p, current, _, changes, removes in plans:
                if kind == "Put":
                    writes.append((pk, dict(p["Item"])))
                elif kind == "Delete":
                    writes.append((pk, None))
                elif kind == "Update":
                    base = _deep(current) if current is not None else dict(p["Key"])
                    writes.append((pk, _apply(base, changes, removes)))
            for pk, value in writes:  # only now: a path error above leaves every item as it was
                if value is None:
                    self.items.pop(pk, None)
                else:
                    self.items[pk] = value
        return {}

    _COND = re.compile(r"^\s*(#\w+)\s*(=|<=|>=|<|>)\s*(:\w+)\s*$")

    def query(self, KeyConditionExpression, ExpressionAttributeNames=None, ExpressionAttributeValues=None,
              IndexName=None, ExclusiveStartKey=None, Limit=None, ScanIndexForward=True):
        names, values = ExpressionAttributeNames or {}, ExpressionAttributeValues or {}
        if IndexName:
            if IndexName not in self.indexes:
                raise ExpressionError(f"The table does not have the specified index: {IndexName}")
            hash_attr, sort_attr = self.indexes[IndexName]
        else:
            hash_attr, sort_attr = self.key, self.range_key
        parts = re.split(r"\s+AND\s+", KeyConditionExpression.strip(), flags=re.I)
        conditions, used_n, used_v = [], set(), set()
        for part in parts:
            m = self._COND.match(part)
            if not m:
                raise ExpressionError(f"cannot parse key condition {part!r}")
            name_token, op, value_token = m.groups()
            if name_token not in names or value_token not in values:
                raise ExpressionError("key condition uses an undefined name or value")
            used_n.add(name_token)
            used_v.add(value_token)
            conditions.append((names[name_token], op, values[value_token]))
        if set(names) != used_n or set(values) != used_v:
            raise ExpressionError("ExpressionAttributeNames/Values contain unused entries")
        if conditions[0][0] != hash_attr or conditions[0][1] != "=":
            raise ExpressionError("a key condition needs an equality on the partition key first")
        for attr, _, _ in conditions[1:]:
            if attr != sort_attr:
                raise ExpressionError(f"{attr} is not the sort key of {IndexName or 'the table'}")
        ops = {"=": lambda a, b: a == b, "<": lambda a, b: a < b, "<=": lambda a, b: a <= b,
               ">": lambda a, b: a > b, ">=": lambda a, b: a >= b}
        with self.lock:
            matched = []
            for item in self.items.values():
                if hash_attr not in item or (sort_attr and sort_attr not in item):
                    continue  # sparse index: items without the index keys are not in it
                if all(ops[op](item.get(attr), value) for attr, op, value in conditions):
                    matched.append(dict(item))
        order = (lambda i: (i.get(sort_attr), str(self._pk(i)))) if sort_attr else (lambda i: str(self._pk(i)))
        matched.sort(key=order, reverse=not ScanIndexForward)
        start = 0
        if ExclusiveStartKey:
            marker = str(ExclusiveStartKey["marker"])
            start = next((i + 1 for i, item in enumerate(matched) if str(self._pk(item)) == marker), len(matched))
        size = Limit or self.page_size
        page = matched[start:start + size] if size else matched[start:]
        result = {"Items": page, "Count": len(page)}
        if size and start + size < len(matched):
            result["LastEvaluatedKey"] = {"marker": str(self._pk(page[-1]))}
        return result
