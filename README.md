# Blanket Relay

**Keep every blanket accounted for, from donation to delivery.** Blanket Relay gives a campus drive coordinator one place to see shelter needs, available stock, assigned pickups, and blankets awaiting return. When a delivery falls short, Relay Rescue explains a feasible next trip using stock, volunteer capacity, availability, travel estimates, and the shelter’s deadline. A coordinator approves the plan; stock never moves on its own.

The app opens with **Cognito sign-in and an empty drive**. It includes no people, shelters, or database records. [AWS open-source Cedar](https://docs.cedarpolicy.com/) checks permissions on the server, and SQLite records stock and history.

## Run it yourself

This setup is verified on **Linux x86-64 with Python 3.14**. You need an AWS account to create a Cognito user pool. An AWS access key, client secret, hosted database, maps, and payment integration are **not** needed.

### 1. Create a Cognito pool

In the [Cognito console](https://console.aws.amazon.com/cognito/):

1. Create a user pool with **email sign-in, self-registration, and email verification**.
2. Add a user pool domain with **managed login**.
3. Create a **public app client**, without a client secret. Enable the authorization-code grant with PKCE, `openid` and `email` scopes, and read access to `email` and `email_verified`.
4. Register this callback exactly: `http://127.0.0.1:5000/auth/callback`.

Keep the **Region**, **user pool ID**, and **app client ID** handy. The app requires a verified email claim; without it, sign-in is denied. Its discovery URL uses the pool ID, not the managed-login domain:

```text
https://cognito-idp.REGION.amazonaws.com/POOL_ID/.well-known/openid-configuration
```

AWS documents [managed login](https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-user-pools-managed-login.html), [PKCE](https://docs.aws.amazon.com/cognito/latest/developerguide/using-pkce-in-authorization-code.html), and [app-client attributes](https://docs.aws.amazon.com/cognito/latest/developerguide/user-pool-settings-client-apps.html). There is no separate Cognito domain field in `.env`; the app discovers that endpoint from the pool metadata.

### 2. Install the app and Cedar

From the project root, run:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
mkdir -p .local/bin
curl -L --fail --silent --show-error \
  https://github.com/cedar-policy/cedar/releases/download/cedar-policy-cli-v4.14.0/cedar-policy-cli-x86_64-unknown-linux-gnu.tar.xz \
  -o /tmp/blanket-cedar.tar.xz
tar -xJf /tmp/blanket-cedar.tar.xz -C /tmp
cp /tmp/cedar-policy-cli-x86_64-unknown-linux-gnu/cedar .local/bin/cedar
chmod +x .local/bin/cedar
.local/bin/cedar --version
cp example.env .env
```

Edit `.env` using your Cognito values. Set `SECRET_KEY` to a fresh value from `python3 -c 'import secrets; print(secrets.token_hex(32))'`.

| Setting                | Value                                                   |
| ---------------------- | ------------------------------------------------------- |
| `COGNITO_METADATA_URL` | Discovery URL above, with your Region and pool ID.      |
| `COGNITO_CLIENT_ID`    | Your public app client ID.                              |
| `COGNITO_REDIRECT_URI` | The exact registered callback.                          |
| `SECRET_KEY`           | A new random value for server sessions.                 |
| `BLANKET_TIMEZONE`     | Time zone for deadline forms; `example.env` uses `UTC`. |

Load the file and start the app:

```sh
set -a; . ./.env; set +a
.venv/bin/python app.py
```

Open **http://127.0.0.1:5000** and choose **Sign in or sign up**. Missing Cognito settings prevent sign-in; an empty `SECRET_KEY` prevents startup.

### 3. Start a drive

Sign up with an email you control and verify it in Cognito. Find that user’s `sub` in the pool, then open a second terminal and run:

```sh
set -a; . ./.env; set +a
.venv/bin/flask --app app bootstrap-admin --sub 'ADMIN_COGNITO_SUB' --email 'admin@example.test'
```

Use the verified account’s actual subject and email. Refresh the app to create an **empty drive**. Record blankets in **Stock**, add shelter needs in **Requests**, and invite a volunteer from **People**. The app shows a one-use invitation link; copy it to the intended person. They sign up with the invited, verified email and land on **My pickups**. Invitations expire after 72 hours and are not emailed by the app.

No one becomes an admin just by signing up. Until bootstrapped or invited, a verified account sees **No drive access yet**. Invitation links point to `127.0.0.1`, so a volunteer on another computer needs a reachable hosted instance.

## Built to keep the count honest

- **SQLite** keeps each drive in its own file and records every stock change with actor, time, and reason. A reservation, its stock check, and its history entry share one `BEGIN IMMEDIATE` transaction. Unaccepted blankets remain **awaiting return** until someone confirms a physical return.
- **Cedar** checks current membership and assignment ownership for viewing, reassigning, approving Rescue plans, completing pickups, and exporting data. A stale preview is refreshed before approval. Missing or failing authorization blocks the action.
- **Cognito** handles signup and email verification. Blanket Relay stores memberships, invitations, and server sessions locally. Back up the account registry and drive files together.

## Dependencies

[Flask 3.1.0](https://pypi.org/project/Flask/3.1.0/) (BSD-3-Clause), [Authlib 1.9.12](https://pypi.org/project/Authlib/1.9.12/) (BSD-3-Clause), [Requests 2.34.2](https://pypi.org/project/requests/2.34.2/) (Apache-2.0), Python’s [`sqlite3`](https://docs.python.org/3/library/sqlite3.html), and the official [Cedar CLI 4.14.0](https://github.com/cedar-policy/cedar/releases/tag/cedar-policy-cli-v4.14.0) (Apache-2.0).

One admin has completed live Cognito sign-in. The full two-account Cognito invitation and revocation flow still needs a live check before a real pilot.
