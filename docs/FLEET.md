# FleetPump — one console, one repository, every petrol pump

**One repository for everything:** `brlabs-creation/fleetPumpMain`. It holds the code of the console AND of every
pump. There is **no new GitHub repository per pump**, so 5 pumps or 500 pumps is the same work.

```
                    brlabs-creation/fleetPumpMain  (one code)
                                 │  every push to main
      ┌──────────────┬───────────┼──────────────┬──────────────┐
  Vercel: fleetpump  Vercel: ramfuels   Vercel: shivfuels   …  (one Vercel project per pump)
  FLEET_CONSOLE=1    its own settings   its own settings
  console Supabase   its own Supabase   its own Supabase
```

Each pump = its own **Vercel project** (made from the same repository) + its own **Supabase** + its own settings
(name, keys, WhatsApp, Tally login). The settings decide which pump it is — not the code.

## 1. Put the FleetPump console online (once)
1. Supabase → New project `fleetpump` → Connect → Transaction pooler URI (port 6543) → this is `DATABASE_URL`.
2. Vercel → Add New → Project → import `brlabs-creation/fleetPumpMain` → name it **fleetpump** → Environment Variables:
   | Name | Value |
   |---|---|
   | `FLEET_CONSOLE` | `1` |
   | `DATABASE_URL` | from step 1 |
   | `SECRET_KEY` | any long random text |
   | `SETUP_CODE` | a code you choose, for your first login |
   | `FLEET_SYNC_TOKEN` | any long random text (also the master of every pump's Tally robot key) |
   | `GITHUB_TOKEN` | GitHub token (classic, scopes **repo** + **workflow**) |
   | `GITHUB_REPO` | `brlabs-creation/fleetPumpMain` |
   | `VERCEL_TOKEN` | Vercel → Account Settings → Tokens |
   | `VERCEL_TEAM_ID` | only if the pumps live in a Vercel team |
   Deploy → open it → setup code → create your login.
3. GitHub → `fleetPumpMain` → Settings → Secrets and variables → Actions:
   secrets `FLEET_PAT` (the same GitHub token) and `FLEET_API_TOKEN` (= `FLEET_SYNC_TOKEN`), variable
   `FLEET_MASTER_URL` (the console's address, e.g. `https://fleetpump.vercel.app`).

## 2. New pump — on the pump's OWN Gmail, GitHub and Vercel (recommended, fully transparent)
1. Console → Generate a pump → **1 Gmail**: make the suggested Gmail (e.g. ramfuels@gmail.com).
2. With that Gmail: **GitHub** account (e.g. `ramfuels`) → new EMPTY private repository `ramfuels-pump` →
   Settings → Collaborators → add the FleetPump GitHub account (Write).
3. **Vercel** account → Continue with GitHub (the pump's GitHub) → Account Settings → Tokens → Create.
4. Console → pump page → Details: repository `ramfuels/ramfuels-pump` → **2 Keys**: DATABASE_URL, the pump's own
   VERCEL_TOKEN, its own GITHUB_TOKEN (for the Tally robot), AI / WhatsApp / Tally keys.
5. **3 Launch**: checks access (accepts the invitation itself) → copies the system into the pump's repository →
   makes the Vercel project in the pump's Vercel with every setting → deploy → live. **4 Owner & kit**.
BR LABS' tokens never go into a pump's Vercel. Updates: every push to fleetPumpMain is copied to each pump's
repository (fleet-sync), and its own Vercel deploys it. Untick *Get every update* to hold one pump.

(Pumps can also run straight from fleetPumpMain on BR LABS' Vercel — leave the repository empty.)

## 3. Updates
- Push to `main` → every pump updates by itself (Vercel builds each project).
- **Hold a pump:** untick *Get every update* → it stays on the version it runs now (FleetPump pins its Vercel to that
  commit). Tick it again → it gets the newest version at once. Useful to try a change on one pump first.
- Feature switches per pump; licence suspend / renew / valid-until; lock 3 days after expiry; 10 days offline grace.

## 4. Tally robot — one robot for every pump
The robot (`.github/workflows/tally-agent.yml`) lives once in fleetPumpMain. A pump starts it with its own name and
address; the robot works out that pump's key itself (HMAC of `FLEET_API_TOKEN`, the same as the pump's
`TALLY_ROBOT_KEY`) and asks the pump for its own Tally login. Nothing secret is in the run inputs, so it is safe even
while the repository is public. Each pump runs its own queue (one Tally session per pump at a time).

## 5. Sai Fuel Mart
It keeps its own repository (`binayakchoudhury08/sai-fuel-mart`) for now; fleet-sync copies every update there.
Later it can move to fleetPumpMain too: Vercel → Sai Fuel Mart project → Settings → Git → connect
`brlabs-creation/fleetPumpMain`, and on its pump page leave the repository empty. Same database, same data.

## Other projects later
The same pattern works for any product: one repository per **product** (not per customer), one Vercel project +
one database per customer, a console that holds the customer list and settings.
