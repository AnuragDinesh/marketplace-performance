# Ten x You Marketplace Sales (Vercel)

Static dashboard (`index.html`, `login.html`) plus three Python functions:

| Path | What it does |
|---|---|
| `api/data.py` | Pulls dropship Sales Orders and B2B Sales Invoices from the ERP, 4 queries in parallel (~2 s). CDN-cached 5 min. |
| `api/login.py` | Checks the password and sets a 30-day sign-in cookie. `?logout=1` signs out. |
| `api/customers.py` | The shared customer list for each POs tab, stored in Postgres (Neon). |
| `api/myntra.py` | Myntra SOR: sales-report uploads, the Myntra catalogue (Myntra SKU code â†’ GTIN â†’ ERP item), and the nightly 9 pm Myntra price check (Vercel cron). Prices are stored only when they change. |
| `api/amazon.py` | Amazon SOR: uploads of Vendor Central's Sales report (ASIN view). Each upload replaces the days it covers; a multi-day report is spread evenly over its days. |
| `middleware.js` | Locks every page and API behind the sign-in. |

## Environment variables (Vercel â†’ Project â†’ Settings â†’ Environment Variables)

| Name | Value |
|---|---|
| `SITE_PASSWORD` | The team password. Change it any time and redeploy: everyone gets signed out. |
| `ERP_API_KEY` | ERP API key (same one the ERP connector uses) |
| `ERP_API_SECRET` | ERP API secret |
| `DATABASE_URL` | Added automatically when you connect a Neon database (Storage tab) |
| `CRON_SECRET` | Any long random text. Vercel sends it with the 9 pm price check so only Vercel can trigger it. |
| `APIFY_TOKEN` | Apify Console → Settings → API & Integrations → Personal API token. Myntra blocks Vercel's servers, so the price check runs as a job on Apify (Cheerio Scraper through Apify's Indian residential proxy); Vercel starts it at 9 pm and collects it at 10 pm or on the next dashboard load. |

Without `SITE_PASSWORD` the site stays locked and says so. Without a database the customer lists show the defaults and can't be changed.

## Deploy

1. Create an empty private GitHub repo and push this folder to it.
2. Vercel â†’ Add New â†’ Project â†’ import the repo. Framework preset: **Other**. No build command. Deploy.
3. Add `SITE_PASSWORD`, `ERP_API_KEY`, `ERP_API_SECRET` under Settings â†’ Environment Variables (Production, Preview).
4. Storage â†’ Create Database â†’ **Neon** (Postgres) â†’ connect to this project.
5. Deployments â†’ â‹¯ on the latest â†’ **Redeploy** so the new variables take effect.
