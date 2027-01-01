# What is covered

Every service keeps its state in memory. Restart, or press "Start over" on the page, and the country is new again.

"Checked" means that the test suite validates the messages against the file the project publishes, at the commit pinned in [scripts/fetch_specs.sh](../scripts/fetch_specs.sh).

## Sign-in: eSignet 2

Base address: `/v1/esignet`. Checked against `docs/esignet-openapi.yaml`.

| Works | Missing |
| --- | --- |
| Discovery, JWKS | DPoP, encrypted tokens |
| Authorization code flow with login and consent pages | Biometrics, password, wallet and knowledge sign-in |
| PKCE, pushed authorization requests | Updating and disabling clients |
| `private_key_jwt` with RS256, PS256 or ES256 | Remembered consent, `prompt`, `max_age` |
| `claims` parameter, essential and voluntary claims | Introspection |
| Different subject for each relying party | The JavaScript flow API (`/flow/...`) |
| Userinfo as a signed JWT | |

Register your own client with `POST /v1/esignet/client-mgmt/client`, or use `demo-client`, which may return to any address on localhost. Its private key is at `/_pocket/demo-client`.

Tokens are signed with PS256, the default that eSignet 2's guide names. eSignet 1 used RS256: start with `--signing-alg RS256` for that.

For scripts, add `pocket_login=<national ID>` to the authorize address. It skips the pages, accepts every claim and returns a code at once.

## Registries: SPDCI 1.0.0

Base addresses: `/social` and `/civil`, each with `/registry/sync/search`, `/registry/search`, `/registry/sync/txn/status` and `/registry/txn/status`. Checked against `social_api_v1.0.0.yaml` and `crvs_api_v1.0.0.yaml`.

- `query_type` can be `idtype-value` (UIN, PHONE, HOUSEHOLD) or `predicate`. `expression` and GraphQL are refused.
- The entries of a predicate list are joined with "and", in the order of `seq_num`. Inside one entry, `condition` joins the two expressions, and `not` means "the first and not the second".
- Predicates can use `UIN`, `given_name`, `surname`, `name`, `sex`, `birth_date`, `age` and `region_code`. The social registry adds `phone_number`, `is_disabled`, `household_id`, `household_size`, `poverty_score` and `registration_date`. The civil registry adds `death_date` and `is_deceased`.
- `response_entity: "Group"` returns households.
- Pages hold 20 records unless you ask for another size, up to 100.
- Missing: subscriptions and notifications, disability, farmer and beneficiary registries, encryption.

## Mapper and payments: G2P Connect 1.0.0

Checked against `mapper_core_api_v1.0.0.yaml` and `disburse_core_api_v1.0.0.yaml`.

- `/mapper/resolve`, `link`, `update` and `unlink`, each also under `/mapper/sync/`.
- `/disburse` and `/disburse/sync/disburse`, and `/disburse/sync/txn/status` to ask what happened.
- The programme's account is `account:relief-fund@treasury`, with 1,000,000 to spend.
- A `reference_id` works once. Using it again is refused with `rjct.reference_id.duplicate`.
- A batch's callback goes out when its slowest payment is settled.
- Missing: file uploads, search, encryption.

## Both of the above

- `sender_uri` may be a base address or the full callback address. The last part, such as `/on-search`, is added when it isn't there.
- Message signatures are neither made nor checked.
- Start with `--strict` to require a bearer token. Get one from `POST /oauth2/client/token` with `client_id=demo-system` and `client_secret=demo-secret`.

## Payment switch: Mojaloop FSPIOP 1.1

Base address: `/switch`. Checked against `fspiop-v1.1-openapi3.yaml`.

- `/participants`, `/parties`, `/quotes` and `/transfers`, with their callbacks and error callbacks.
- `bluebank` and `greenwallet` are played by pocketdpi. `testbank` is yours from the start, and its callbacks land in the inbox.
- Register your own bank with `POST /_pocket/participants` and `{"fspId": "mybank", "callbackUrl": "http://..."}`. It can send and receive.
- The Interledger condition and fulfilment are computed and checked as the API definition describes. Transfers reserve first, commit on the fulfilment, and are undone when they expire.
- Sending the same transfer again is safe. Sending a different one with the same ID gives error 3106.
- Missing: request-to-pay, authorizations, bulk calls, FX, signatures, settlement windows.

## Test controls

These belong to pocketdpi and not to any standard. All of them are under `/_pocket/`.

| Call | What it does |
| --- | --- |
| `GET people`, `GET people?all=1` | The test people, or everyone, with accounts and balances |
| `PATCH people/{id}` | Set a person's `note` or `death_date` |
| `GET payments` | Every credit that was made |
| `GET events?after=0` | Every call and callback, with bodies |
| `GET inbox`, `DELETE inbox` | Callbacks that were sent to `/_pocket/inbox/...` |
| `POST faults` | `{"path": "/disburse", "status": 503, "delay_ms": 0, "times": 2}` breaks or slows the next calls |
| `POST participants` | Register a bank on the switch |
| `POST reset` | A new country, with `{"seed": 2, "people": 500}` if you like |

## Mistakes in the published files

Found while checking, on 1 January 2027. pocketdpi accepts both readings where it can.

- **G2P Connect, disburse:** the payment request requires a field called `disburemsents`, while the field it defines is `disbursements`.
- **G2P Connect, mapper and disburse:** the synchronous calls list another call's `action`, for example `link` for resolve and `on-search` for every answer.
- **SPDCI, search:** two references inside the predicate query point to places that don't exist, so strict code generators stop there.
- **SPDCI and G2P Connect:** the answer to a status call names its `txn_type` `search` in one and `on-search` in the other.
