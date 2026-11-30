from pathlib import Path
from tempfile import TemporaryDirectory

from deepheart.memory import MemoryPrincipal, MemoryStore

with TemporaryDirectory() as directory:
    store = MemoryStore(Path(directory) / "memory.sqlite")
    store.put_rule(
        "locker-fee", "订单未满 5000 分，自提柜运费收 125 分。",
        scope="space", space_id="shop-a",
        verifier="operator", source_ref="shipping-rule-1",
    )

    for shop in ("shop-a", "shop-b"):
        reader = MemoryPrincipal("export-orders", "coder", shop)
        rules = store.get_rules(reader)
        print(shop, [rule["text"] for rule in rules])
