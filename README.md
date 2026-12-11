<p align="center">
  <a href="https://raw.githubusercontent.com/xiongweiluo/reloop-scout/main/docs/media/reloop-scout.mp4">
    <picture>
      <source media="(prefers-reduced-motion: reduce)" srcset="docs/media/cover.webp">
      <img src="docs/media/return.webp" alt="ReLoop Scout follows a red chair from a photo review to a staff stability check and an illustrative CHF 20 offer." width="100%">
    </picture>
  </a>
</p>

<p align="center">
  <strong><a href="https://raw.githubusercontent.com/xiongweiluo/reloop-scout/main/docs/media/reloop-scout.mp4">▶ Watch the 49-second demo</a></strong> &nbsp; · &nbsp;
  <a href="#quick-start">Run locally</a> &nbsp; · &nbsp;
  <a href="#two-missing-dowels">Try a return</a> &nbsp; · &nbsp;
  <a href="#inside-scout">Agent design</a> &nbsp; · &nbsp;
  <a href="#testing">Tests</a>
</p>

# ReLoop Scout

**Can this chair go back on the sales floor?** A photo shows the paint wearing off. It tells you very little about whether the joint will hold.

ReLoop Scout helps store staff inspect returned furniture, calculate a buyback offer and decide what happens next. Scout flags what it can see and asks for a hands-on check. Staff choose a route and approve the work order.

The [short film](docs/media/reloop-scout.mp4) follows the chair, then goes behind the scenes to show how Scout calls tools. It has on-screen English text and no audio. The chair and its CHF 20 offer illustrate the idea. The hands-on example below uses a shelf from the bundled catalogue.

## Quick start

The full staff workflow runs locally **without an API key**. These commands use Python 3.13 on macOS or Linux.

```sh
git clone https://github.com/xiongweiluo/reloop-scout.git
cd reloop-scout
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m streamlit run app.py
```

Open [the workbench](http://127.0.0.1:8501) and sign in with a fictional staff ID such as `demo-staff` and any made-up password. Keep the demo on your own computer. Its local sign-in is for practice.

## Two missing dowels

<img align="right" src="data/catalogue/202.758.14.jpg" alt="White four-compartment KALLAX shelving unit" width="26%">

A customer brings in a **KALLAX** shelf. The panels look fine. Halfway through intake, you find two wooden dowels are missing. Can the workshop take the job?

1. **Identify the shelf.** Select **Scan new item**, enter `20275814`, choose **Customer buyback** and confirm the match.
2. **Inspect it.** Open the condition checklist. Record the label, panel and stability checks for this fictional return. Confirm the grade and offer. **Refund card issued** simulates a payout.
3. **Change the count.** In **Check fittings**, mark two units of part `101339` as missing. Confirm the count. Scout reopens the affected check. Document the shortage, reconfirm the grade and continue with the same count. Any issued refund stays on file.
4. **Hand it off.** Compare the options and select **Clean and repair** if eligible. Save a draft, review it and send it to the **Recovery workshop**.
5. **Close the loop.** In **Team work orders**, confirm receipt, start the repair and record a successful final inspection before closing.

<br clear="right">

On a fresh database, watch what happens to part `101339` at each step.

| Workshop stock | Available | Reserved | Used |
| --- | ---: | ---: | ---: |
| Staff look up the dowels | 40 | 0 | 0 |
| Scout saves a requested draft | 40 | 0 | 0 |
| Staff approve the repair | 38 | 2 | 0 |
| The workshop closes the order | 38 | 0 | 2 |

Want to try the scanner? Open the [sample QR label](tests/fixtures/lennart-label-qr.png) on a second screen and choose **Scan label**. It identifies the LENNART drawer unit, article `303.261.77`.

## Inside Scout

![Streamlit sends photos for structured review and staff questions to an agent with seven Python tools. Staff verify findings and approve orders. SQLite stores orders and reservations.](docs/media/architecture.webp)

The diagram shows the optional OpenAI API setup. Both agent roles use the same [Python integration](recovery/llm.py).

- **Photo assessment** turns an image and product context into findings tied to the source photo. Staff record physical checks separately, including anything they cannot verify.
- **Workbench assistance** uses the open case to select from seven tools. Ask *“How many wooden dowels are available?”* and Scout can call `check_spare_stock`. Ask it to save the selected route and it can call `create_ticket` for a draft.
- **Staff approval** triggers a fresh check of the order revision and available parts. [SQLite](recovery/tickets.py) records approval and any reservations in one transaction. The agent has no approval tool.

<details>
<summary><strong>Explore all seven tools and the rules behind them</strong></summary>

| Staff question or request | Tool |
| --- | --- |
| What have we recorded so far? | `get_case` |
| Which item matches this number? | `get_product` |
| Which fittings belong to it? | `get_manual_parts` |
| How many are available? | `check_spare_stock` |
| Does the workshop have capacity? | `get_resources` |
| Which routes are feasible and what would each return? | `evaluate_recovery_options` |
| Save the route I selected as a draft. | `create_ticket` |

[Valuation rules](recovery/valuation.py) turn the confirmed grade into price references. [Routing rules](recovery/decisions.py) compare resale, repair, parts recovery, recycling and inspection. The [sample data](data/) includes 20 articles, seven example cases and illustrative CHF assumptions.

</details>

<details>
<summary><strong>Enable photo review and chat</strong></summary>

Copy [`.env.example`](.env.example) to `.env`. Set `OPENAI_API_KEY` and `OPENAI_MODEL` locally. Choose a model with image input, structured output and tool calling. Restart the app with

```sh
RECOVERY_MODEL_BACKEND=api python -m streamlit run app.py
```

Alternatively, `RECOVERY_MODEL_BACKEND=codex` uses a separately installed and authenticated Codex CLI. Set `RECOVERY_OFFLINE=1` to disable model calls regardless of the selected backend.

Both backends can send images, notes, questions and tool results to an external service. Use only synthetic or authorized data. Each photo review attempt has a 50-second timeout. A timed-out review retries once if it is still current. Both attempts may incur charges. Staff can continue with the checklist if the service is unavailable.

</details>

<details>
<summary><strong>Where your data lives</strong></summary>

| Local path | Contents |
| --- | --- |
| `var/recovery.db` | Intake records, checks, orders and stock movements |
| `var/evidence-photos/` | Photo evidence linked by content hash |
| `var/evaluation.db` | Practice and study submissions |
| `.env`, `.streamlit/secrets.toml` | Local credentials and configuration |

These files persist between sessions. Git ignores them. Keep them private when sharing a demo or a project folder.

</details>

## Testing

The [test suite](tests/) covers inspection, pricing, stock reservations, handoff and model access. It uses test doubles for model calls. The [load simulation](experiments/desk_load.py) exercises 640 registrations and 128 order receipts across four simulated sites using a temporary database.

```sh
python -m unittest discover -s tests
python -m experiments.desk_load
```

<details>
<summary><strong>Practice cases, timed study and image checks</strong></summary>

Start either workspace from the project root with the virtual environment active.

```sh
RECOVERY_PARTICIPANT_VIEW=practice python -m streamlit run app.py --server.port 8511
RECOVERY_PARTICIPANT_VIEW=study python -m streamlit run app.py --server.port 8512
```

Use a fictional participant code. For an offline trial, choose cohort **0**, pilot case **01**. The timer starts when the case opens. The assisted arm needs a model backend. These workspaces have no staff sign-in. Keep them on loopback.

The 30 practice cards and five multi-image sets use fictional intake notes and catalogue illustrations. Damage described in a case may be absent from the picture. The sample rubric tests the workflow and cannot reproduce the original study results.

List submissions with `python -m evaluator.grade`. Append a receipt ID to score one submission. To verify image hashes offline, choose a fresh output path and run

```sh
python -m experiments.vision regression --deck gallery --verify-photos --output var/gallery-audit.jsonl
```

</details>

## Scope and credits

ReLoop Scout is an independent student team prototype with no official affiliation with IKEA. Product names and article numbers identify sample items. All prices, stock levels and recovery rules are illustrative.

The animation and architecture diagram come from our project presentation. The [catalogue illustrations](data/catalogue/) are approximate studio views generated with ImageGen. [Inter](recovery/fonts/Inter-LICENSE.txt), [ZXing browser](recovery/label_scanner/vendor/LICENSE-zxing-browser) and [ZXing library](recovery/label_scanner/vendor/LICENSE-zxing-library) retain their respective licenses.
