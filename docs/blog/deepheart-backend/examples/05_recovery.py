from pathlib import Path
from tempfile import TemporaryDirectory

from deepheart.runtime.storage.store import EffectConflict, EffectStore

calls = []

def review(operation_id):
    calls.append(operation_id)
    return {"decision": "approve"}

with TemporaryDirectory() as directory:
    db = Path(directory) / "receipts.sqlite"
    operation = "shipping/review/2"
    request = {"tree": "teaching-version-2"}

    first = EffectStore(db).execute(operation, request, review)
    again = EffectStore(db).execute(operation, request, review)
    print(first["decision"], again["decision"], len(calls))

    try:
        EffectStore(db).execute(operation, {"tree": "version-3"}, review)
    except EffectConflict:
        print("同一个回执号不能拿来审另一版")
