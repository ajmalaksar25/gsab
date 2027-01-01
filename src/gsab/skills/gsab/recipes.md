# GSAB recipes

Copy-paste patterns. All async — run inside `asyncio.run(...)`.

## Pull a CSV into a new sheet

```python
import pandas as pd
from gsab import SheetConnection, SheetManager, Schema, Field, FieldType

df = pd.read_csv("laptops.csv")
schema = Schema("laptops", [
    Field("brand", FieldType.STRING, required=True),
    Field("model", FieldType.STRING),
    Field("ram_gb", FieldType.INTEGER),
    Field("price_eur", FieldType.FLOAT),
])

db = SheetManager(SheetConnection(), schema)
await db.create_sheet("Laptops")
n = await db.from_dataframe(df)        # bulk insert every row; returns count
```

## Server-side query (filter/sort/aggregate on Google's side)

```python
# columns are letters: A=brand, B=model, C=ram_gb, D=price_eur
top = await db.query("SELECT A, D WHERE D > 1000 ORDER BY D DESC LIMIT 5")
avg = await db.query("SELECT AVG(D)")           # aggregates stay gviz-native
db.column("price_eur")                          # -> "D"
```

## Read into pandas and plot / analyze

```python
out = await db.to_dataframe({"ram_gb": {"$gte": 16}})
out.describe()
# native in-sheet chart instead of a Python plot:
await db.chart(x="brand", y="price_eur", kind="BAR", title="Price by brand")
```

## Idempotent writes (upsert on a primary key)

```python
schema = Schema("users", [
    Field("id", FieldType.INTEGER, primary_key=True),   # enforced unique key
    Field("name", FieldType.STRING),
    Field("plan", FieldType.STRING, default="free"),   # default => optional
])
db = SheetManager(SheetConnection(), schema)
await db.create_sheet("Users")

await db.insert({"id": 1, "name": "Ada", "plan": "pro"})
# await db.insert({"id": 1, ...})        # -> DuplicateKeyError (id already exists)

await db.upsert({"id": 1, "plan": "free"})             # -> "updated" (name kept)
await db.upsert({"id": 2, "name": "Lin"})              # -> "inserted"
await db.bulk_upsert([{"id": 1}, {"id": 3, "name": "Eve"}])  # -> {"inserted": 1, "updated": 1}
```

It's a read-check-write (Sheets has no conditional write): two concurrent upserts of the
same *new* key can both insert. Pass `key="field"` to upsert on a non-PK column.

## Publish a sheet to a public link

```python
await db.create_sheet("Public data")
await db.bulk_insert([{ "id": 1, "name": "Ada" }])
url = await db.share()           # anyone with the link can view; returns the URL
print(url, "·", db.csv_url)      # csv_url is publicly fetchable once shared
# pandas.read_csv(db.csv_url)    # ...or load it anywhere, no auth needed
await db.unshare()               # revoke
```

Works on the default `drive.file` scope (GSAB owns the sheets it creates). Only sheets GSAB
created, not a user's pre-existing ones.

## Encrypted fields

```python
from cryptography.fernet import Fernet
key = Fernet.generate_key().decode()            # store in an env var; keep it stable

schema = Schema("users", [
    Field("id", FieldType.INTEGER, required=True),
    Field("ssn", FieldType.STRING, encrypted=True),
])
db = SheetManager(SheetConnection(), schema, encryption_key=key)
await db.create_sheet("Users")
await db.insert({"id": 1, "ssn": "123-45-6789"})   # sealed before it reaches the sheet
rows = await db.read()                              # decrypted on read
```

## Robust error handling

```python
from gsab import GSABError, AuthError, NotFoundError, ValidationError

try:
    await db.query("SELECT bogus")
except ValidationError as e:
    print("bad query:", e)        # also a ValueError
except AuthError:
    print("run `gsab auth login`")
except GSABError as e:
    print("gsab error:", e)       # catch-all; transient errors already retried
```

## Use an existing spreadsheet (instead of create_sheet)

```python
# once per sheet, in a terminal: gsab open "LINK"
db = await SheetManager.from_sheet(SheetConnection(), "LINK")   # text columns, from the header row
rows = await db.read()

# with your own column types; the tab must match schema.name
db = SheetManager(SheetConnection(), schema, sheet_id="LINK")
```

## Servers / CI (no browser)

```bash
export GSAB_SERVICE_ACCOUNT=/path/to/service-account.json
# share the spreadsheet with the service account's email, then:
python your_app.py     # SheetConnection() picks it up automatically
```
