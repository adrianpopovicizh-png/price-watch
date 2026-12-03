# Price watch

Checks your items once a day and emails **adrian.popovici.zh@gmail.com** only when
your exact version (colour, size, …) is in stock **and** the price is clearly below
its usual price, or at/under a target you set. There are no weekly newsletters.

- `items.yaml`: what to watch, plus the alert settings
- `tracker.py`: the checker (reads Shopify shops like G.H. Bass directly, and other shops through the product data built into their pages)
- `.github/workflows/daily-check.yml`: runs the checker every morning on GitHub's servers
- `docs/index.html`: the dashboard, rebuilt after each check
- `data/history.json`: the price history (created on the first run)

## One-time setup (about 15 minutes)

### 1. Let the Gmail account send the alerts
The alerts are sent by adrian.popovici.zh@gmail.com, to itself.
1. Sign in to that account and turn on **2-Step Verification**: Google Account → Security.
2. Open <https://myaccount.google.com/apppasswords>, create an app password called "price watch" and copy the 16-letter code.
   Google only shows the code once. It works only for sending mail, and you can revoke it at any time.

### 2. Put the project on GitHub
1. Create a free account at <https://github.com> if you don't have one.
2. **New repository** → name it `price-watch` → **Public** (GitHub's free dashboard hosting needs this) → Create.
3. **Add file → Upload files** → drag in everything from this folder.
   On a Mac the `.github` folder is hidden: press **Cmd + Shift + .** in Finder to show it, then drag it in too.
   You can also create it by hand: **Add file → Create new file**, name it `.github/workflows/daily-check.yml`, and paste the file's contents.

### 3. Add the email secrets
Go to the repository's **Settings → Secrets and variables → Actions → New repository secret** and add these three:

| Name | Value |
|---|---|
| `SMTP_USER` | `adrian.popovici.zh@gmail.com` |
| `SMTP_PASSWORD` | the 16-letter app password |
| `MAIL_TO` | `adrian.popovici.zh@gmail.com` |

Secrets stay hidden even though the repository is public.

### 4. Turn on the dashboard
Go to **Settings → Pages → Build and deployment**, choose **Deploy from a branch**, then branch `main` and folder `/docs`, and save.
The dashboard will be at `https://<your-github-name>.github.io/price-watch/`.

### 5. Test it
1. Open **Actions → Daily price check → Run workflow**, tick **Only send a test email**, and run it. A test email should arrive within a minute.
2. Run it again without the tick. This does a first real check and fills the dashboard.

After that it runs by itself every morning at about 06:20 (07:20 in summer).

## Adding an item
- **Easiest:** paste the product link to Claude. Claude asks which colour and size you want and adds the item.
- **By hand:** open `items.yaml` on GitHub, click the pencil icon, copy the example block, and commit.
  If you're not sure what the shop calls its options ("Size", "Color", "Width"…), run `python tracker.py --inspect <link>` on your computer, or ask Claude.

## Good to know
- **"Usual price"** is the median price over the last 60 days. It needs 7 days of data first. Until then, only a `target_price` can trigger an alert.
- **Your size is the trigger.** If your size is sold out, you get no email, even at a great price. You do get one if it comes back in stock while the price is still low.
- **No repeats.** You get one email per drop. Another comes only if the price falls a further 3%, or after the deal has ended and a new one starts.
- **Broken items:** if a shop blocks the checker or changes its page, you get a single email after 3 failed days.
- **Currency:** the checker runs on servers in the US, so shops that adapt to the visitor (like G.H. Bass) answer in USD. Drops are still drops.
  If a shop has a Swiss link (e.g. `/en-ch/products/...`), use that link instead.
- **The repository is public,** so the list of tracked items and their prices is visible to anyone who finds it. Your email password is not.
