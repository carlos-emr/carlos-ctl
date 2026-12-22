# Native form specification — test snapshot

`spec/v1/` is a copy of the schemas that `carlos-emr` ships in its web
application (`src/main/resources/native-forms/spec/v1/` in
`carlos-emr/carlos`), and `V*.sql` are copies of the migrations that create
the tables of the form engine. Do not edit them here.

`carlos-ctl` itself reads the schemas of the deployed web application. The
suite uses this snapshot, or the checkout named by `CARLOS_SRC`; then
`tests/test_forms_package.py` and `tests/test_forms_mariadb.py` also fail if
the snapshot differs from the checkout. Refresh it with:

```bash
cp /path/to/carlos/src/main/resources/native-forms/spec/v1/{common,inventory,manifest,policy}.schema.json tests/fixtures/native-forms/spec/v1/
cp /path/to/carlos/database/mysql/migration/common/{V*__native_form_{ledger,store},V*__index_patients_of_form_history}.sql tests/fixtures/native-forms/
```
