# Scrape worker

A scrape worker is a small container on another machine you own (a Mac, an Oracle Cloud server). It
runs the **LinkedIn keyword searches** of your JobNavigator from that machine's network. It asks
JobNavigator for work over HTTPS, reads the result pages and posts the raw rows back. Filters,
deduplication, H-1B checks, scoring and storage stay on the server. The worker has no browser, no
database, no LinkedIn sign-in and no proxy.

**LinkedIn's User Agreement prohibits automated access, from any machine.** A worker spreads and paces
the searches; it does not make them allowed. Use it at your own risk ([disclaimer](../LEGAL_DISCLAIMER.md)).

## Test the machine first

This makes one single-page LinkedIn search and prints the status and the row count. It needs no server
and no token:

```sh
git clone https://github.com/vesaias/JobNavigator.git && cd JobNavigator    # or your own fork
docker build -t jobnavigator-worker worker/
docker run --rm jobnavigator-worker check --term "platform engineer" --location "New York"
```

`status: ok` with 10 rows: LinkedIn answers this address. `429`, `999`, `403` or "unexpected page":
it refuses it. Do not repeat the check to get through; try hours later, or use another machine.

## Set it up

JobNavigator needs an **https** address that the other machine can open. The worker refuses plain http
(except localhost), because its token would travel unencrypted. A sign-in page in front of
JobNavigator (Cloudflare Access and similar) must let `/api/worker/*` through.

1. **Settings › Scrape workers**: type a name, press **Add worker**, copy the token. It is shown once.
2. On the other machine, in the `worker` folder:

   ```sh
   printf '%s' 'jnw_…' > token
   JN_SERVER_URL=https://jobs.example.com docker compose up -d --build
   docker compose logs -f        # "polling https://…"
   ```

   The container runs as user id 1000 and must be able to read `token`. If your user has another id
   on Linux, run `chmod 644 token`. The **Copy command** button gives a single `docker run` command
   instead; it leaves the token in the shell history.
3. The list in Settings shows the worker as online. Turn on **Use scrape workers**.

**Mac:** Docker Desktop, OrbStack and Colima work, on Apple silicon and Intel. A sleeping Mac runs
nothing: keep it awake (System Settings › Energy, or `caffeinate`), or accept that the searches run on
the server meanwhile.

**Oracle Cloud:** Ampere (arm64) and AMD shapes both work. The worker only connects out, so open no
ingress port. Many boards refuse datacenter addresses, so run `check` before anything else.

**Same home, same address:** a Mac on the server's own home network shares its public address. LinkedIn
sees one client, so such a worker does not add capacity.

## How it behaves

- One search at a time per worker, with **LinkedIn page delay** and **LinkedIn search gap** from
  Settings › Scheduler. Other boards still run on the server.
- LinkedIn answers 429 at random, so the worker asks for the same page again, up to 8 times with 6-20
  seconds on top of the page delay. A search takes at most 15 minutes. After that the pages it has are kept.
- Only a search that got no page at all because of 429s makes the worker rest: 15 minutes, then 30, and
  at most 1 hour. Another refusal (403, 999, a sign-in page) ends the search at once and rests it 30
  minutes, then 1, 2, 4 and at most 6 hours. A clean run ends either.
- A search that a worker took is not repeated in the same run, on the server or on another worker. The
  run reports the error for LinkedIn, as before. Only a worker that vanished without an answer gets its
  search handed out once more.
- While every connected worker rests, LinkedIn is searched from the server itself, signed out and without
  the proxy setting. The server has a cooldown of its own by the same rules. When it rests too, LinkedIn is
  skipped and the run says when the next try is possible. A search that asks LinkedIn only then stays due,
  and the search that waited longest runs first. The other boards run as usual.
- With no worker connected (all asleep), all of them busy, or when none takes the search within a minute,
  LinkedIn is searched from the server as without workers.
- The descriptions of new LinkedIn jobs are still read by the server, one public job page each.

### Stop at known pages

The server sends the worker the ids of the LinkedIn jobs found lately (at most 2000), and the worker
ends a search after **2** result pages in a row with only known jobs. Rows of those pages still count as
seen. LinkedIn does not sort the results strictly by date, so a new job can sit behind known ones: `1`
saves the most requests and misses the most jobs, `0` reads every page.

## Security

The token opens three calls (`/api/worker/claim`, `heartbeat`, `result`) and nothing else. The server
stores only its hash. **Revoke** ends it at once. What a worker sends is checked as untrusted input:
only LinkedIn job URLs, plain text and limited sizes.

## Remove it

`docker compose down` in the `worker` folder (or `docker rm -f jobnavigator-worker`), then **Revoke**.
