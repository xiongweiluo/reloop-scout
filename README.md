# ReLoop Scout

**A furniture buyback and recovery workbench for store staff.** Match a returned item, document its condition, compare recovery options and hand off a work order. The core workflow runs locally with Python, Streamlit and SQLite. AI assistance is optional.

<p align="center">
  <img src="data/catalogue/202.758.14.jpg" width="23%" alt="Four-compartment shelving unit">
  <img src="data/catalogue/004.735.46.jpg" width="23%" alt="White drawer unit">
  <img src="data/catalogue/502.146.78.jpg" width="23%" alt="Open metal shelving">
</p>

Suppose a shelf has a stain and two missing dowels. A photo can show the stain. Someone still needs to count the fittings and check that the shelf is stable. Scout keeps those observations and outstanding checks separate so staff can see what remains to be verified.

## Run locally

Tested with Python 3.13. From a macOS or Linux terminal with access to the repository, run

```sh
git clone https://github.com/xiongweiluo/reloop-scout.git
cd reloop-scout
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m streamlit run app.py
```

Open [the local workbench](http://127.0.0.1:8501). The loopback demo accepts any nonempty staff ID and a made-up password. Use a fictional ID such as `demo-staff` and keep this preview on your own computer.

### Try a shelf return

1. Select **Scan new item** and enter article number `20275814`. Set **Item source** to **Customer buyback**, check the KALLAX match and select **Confirm match**.
2. Under **Photos & condition**, record a stain on the top panel. Record the physical checks, then select **Confirm grade and offer**. Use **Refund card issued** only to simulate a completed payout. Use only synthetic or authorized images.
3. Open **Check fittings**. Record two missing wooden dowels, part `101339`, and confirm the count. Recheck the fittings and confirm the grade again, then continue with the same count. A previously issued refund remains on file.
4. In **Choose action**, compare the available routes and their estimated costs. An unresolved check can send the item to inspection.
5. In **Hand off**, save the selected route as a draft. Review the details before approving it. Approval reserves any parts the route requires.
6. In **Team work orders**, confirm receipt and start work. For a repair, record a successful final inspection before closing the order. Closure records the reserved fittings as used.

For a scanner test, use the [sample LENNART QR label](tests/fixtures/lennart-label-qr.png) with **Scan label**. It identifies article `303.261.77`.

## How Scout works

```mermaid
flowchart LR
    S[Staff] --> UI[Streamlit workbench]
    UI --> P[Python workflow]
    P --> C[(JSON catalogue and rules)]
    P <--> DB[(SQLite orders and stock movements)]
    P --> F[Local evidence files]
    UI <-->|Optional review and chat| A[Scout]
    A <-->|Tool calls and results| P
    S -->|Approve a draft| P
```

| Responsibility | Implementation |
| --- | --- |
| Photo review | [Scout](recovery/llm.py) proposes visible findings and follow-up checks. Staff verify physical conditions. |
| Tool selection | Scout can read a case, look up a product or fittings list, check stock and resources, compare options, and save a draft on request. |
| Pricing and routing | [Valuation](recovery/valuation.py) and [decision rules](recovery/decisions.py) compute offers and compare routes using confirmed inputs and demo assumptions. |
| Approval | The [order store](recovery/tickets.py) checks the current revision and availability before committing approval and any reservations together. Staff control this step. |

For example, ask **“How many dowels are available?”** in an AI-enabled session. Scout can call `check_spare_stock`. Python starts with 40 units in the sample inventory and subtracts unavailable quantities. The lookup leaves inventory unchanged. The separate `create_ticket` tool saves a draft and cannot approve it.

## Optional AI assistance

By default the app skips external model calls, even if the machine has an API key or a signed-in Codex client. To use the API, copy `.env.example` to `.env` and set `OPENAI_API_KEY` and `OPENAI_MODEL` locally. Choose a model that supports images, structured output and tool calls. Restart with

```sh
RECOVERY_MODEL_BACKEND=api python -m streamlit run app.py
```

Alternatively, `RECOVERY_MODEL_BACKEND=codex` selects a separately installed and authenticated Codex CLI. Either backend can send photos, case notes, questions and tool results to an external service. Use only data you have permission to share. Setting `RECOVERY_OFFLINE=1` disables model access even when a backend is selected.

If a photo review times out, Scout retries the current photo set once. The request timeout is 50 seconds per attempt. Both attempts may incur provider charges. If both time out, the photos remain available for a manual retry or a staff inspection.

## Practice and timed study

The default app opens the animated staff sign-in. Start either optional workspace in a separate terminal from the project root with the virtual environment active.

| Workspace | Launch command |
| --- | --- |
| Case practice | `RECOVERY_PARTICIPANT_VIEW=practice python -m streamlit run app.py --server.port 8511` |
| Timed study | `RECOVERY_PARTICIPANT_VIEW=study python -m streamlit run app.py --server.port 8512` |

Use a fictional participant code. For an offline trial choose cohort **0**, pilot case **01**. The timer starts when the case opens. The assisted study arm requires an explicitly selected model backend. The optional workspaces have no staff sign-in and should stay on loopback.

The 30 practice cards and five multi-image sets use fictional intake notes and local catalogue illustrations. They exercise the interface and evidence checks. The illustrations show product types, so damage described in the notes still needs verification. The sample scoring rubric covers evidence, physical checks and proposed action. Scores from these exercises cannot reproduce the original study results.

To list submissions, run `python -m evaluator.grade`. To score one, append its receipt ID. Answers and scores are stored locally in `var/evaluation.db`. Use fictional data throughout.

## Local data and tests

- [Sample data](data/) includes 20 articles, seven example cases, fittings, starting stock and illustrative CHF pricing assumptions.
- The app writes records to `var/recovery.db` and images to `var/evidence-photos/`. These files persist between sessions. Keep them private along with `.env` and `.streamlit/secrets.toml`. Git ignores these locations.
- Run `python -m unittest discover -s tests` from the project root. The suite covers intake, review, pricing, order revisions, stock reservations, staff handoff and model access controls. Model interactions use test doubles.
- Run `python -m experiments.desk_load` for a concurrent registration and handoff simulation on disposable databases.
- Run `python -m experiments.vision regression --deck gallery --verify-photos --output var/gallery-audit.jsonl` to check the image hashes offline. Choose a fresh output path each time.

## Scope and credits

This independent student team prototype demonstrates a possible furniture recovery workflow. IKEA product names and article numbers identify sample items. Prices, availability and recovery rules are illustrative. The project has no official affiliation with IKEA.

The [catalogue illustrations](data/catalogue/) were generated with ImageGen using prompts for unbranded furniture in three-quarter studio views on an off-white background. They are approximate visual aids. The bundled [Inter font](recovery/fonts/Inter-LICENSE.txt), [ZXing browser component](recovery/label_scanner/vendor/LICENSE-zxing-browser) and [ZXing library](recovery/label_scanner/vendor/LICENSE-zxing-library) retain their respective licenses.
