# Partner documents to tested transformations

All paths are under `/transformation-agent/api/v2/transformations`. No new properties and no database migration are needed.

| Call | Purpose |
|---|---|
| `POST /documents` | Read a partner document and return its operations, samples and field rules |
| `GET /presets`, `POST /presets` | The organisation's standard API formats (list; save or delete) |
| `POST /onboard` | Build and test the request and response transformations for one operation |
| `GET /model` | Now also returns `data.field_model`: what has been learned and how well it works |

## Documents

Send `{"filename": "partner.pdf", "content": "<base64>"}`, at most 10 MB before encoding. Supported: PDF with text, `.docx`, `.xlsx`,
Postman collections, OpenAPI/Swagger (JSON or YAML), Markdown and text. Scanned PDFs, `.doc`, `.xls` and password-protected files are
refused with an explanation.

Reading is done by fixed rules inside this service. The file is not stored and is not sent anywhere. Only damage that documents commonly
cause is repaired (wrapped lines, curly quotes, comments, extra commas, `...` placeholders), and every repair is listed in `warnings`.

The ingress must allow a body of about 14 MB on this path; many default to 1 MB and answer 413.

## Standard APIs

The built-in formats are made-up examples. Save the real ones once, in the UI or with:

```json
{"id": "ProcessTxn", "name": "Process transaction", "keywords": "payment|pay bill|vend",
 "request": {"...": "..."}, "response": {"...": "..."},
 "status": {"field": "status", "success": "SUCCESS", "failure": "FAILED"}}
```

Omit `id` to add another API. `{"action": "delete", "id": "ProcessTxn"}` returns to the example. `keywords` and, failing that, the
partner's field names decide which API is suggested for an operation.

## Onboarding

Send `preset`, and `request`, `response` and `errorResponse` as `/documents` returned them. For each direction the service:

1. maps fields: saved scenarios, identical names, the field model, then common billing terms;
2. adds checks from the partner's field table (mandatory, length, allowed values, range) on our mapped request fields;
3. makes missing optional fields blank instead of failing, which matters for declined payments;
4. maps the partner's result code to our status values;
5. renders the sample, each mandatory field left empty, the partner's failure response, and empty and longer lists.

`result` has the same shape as `/generate`. Each entry in `tests` has `expected` (`render` or `reject`) and `ok`. When the renderer cannot be
reached, the transformations are still returned and `test_problem` says why.

**`unmapped_fields` must be resolved before use.** Until then the template sends the document's sample value for every customer. Connect the
field, or map it to `=VALUE`.

Limits on optional fields are not turned into checks, because a check also rejects a missing value.

## The field model

The service's own model: a logistic regression over words in field names, trained only on approved mappings. It is rebuilt from the database
after every approval, so all instances agree, a replaced approval stops counting, and there are no model files or GPU jobs. `GET /model` reports
a held-out check once five payloads are approved.

It matches fields. It does not write templates and is not a language model. It is separate from the experimental transformer in `model-runs/`,
which still trains only when `FEEDBACK_AUTO_TRAIN` is enabled and is never activated automatically.

Approvals are shared by everyone using the same backend identity. In ingress mode that is every caller, across countries and partners.

Synthetic examples: `sample-data/partner-documents/`. Tests: `tests/test_onboarding.py` and `tests/test_end_to_end.py`.
