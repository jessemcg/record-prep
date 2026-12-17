# RecordPrep

<img src="recordprep_icon.svg" alt="RecordPrep icon" width="128" align="right">

A Linux desktop app for preparing court-record PDFs for
[Focus](https://github.com/jessemcg/focus), using the
[Pi coding agent](https://github.com/earendil-works/pi/tree/main/packages/coding-agent)
for AI preparation stages.

- Preserve original page text and images in a citation-aware case bundle.
- Classify pages, organize documents, and map official transcript citations.
- Identify hearing participants and create hearing, report, motion-paper, and minute-order summaries.
- Customize preparation with bundled or personal practice profiles.

## Install

RecordPrep is intentionally distributed as source rather than a Flatpak or Debian
package so that it can be easily modified by a coding agent.
The install has been tested with Ubuntu and Fedora.

With `curl` installed, run as your normal user—not with sudo:

```bash
curl -fsSL https://raw.githubusercontent.com/jessemcg/record-prep/main/scripts/install-bootstrap.sh | bash
```

Installs the latest `main` code into `~/RecordPrep` and asks before installing
missing dependencies. RecordPrep installs fully without Pi or an AI account.
The command becomes available when these installer files are published to `main`.

After confirming RecordPrep is installed, setup offers to install Pi if it is
missing. Press Enter to continue with Pi or type `skip` to finish. For preparation,
open Pi and use `/login` to enter an API key or sign in. Then select an available
model in RecordPrep’s **Model settings**. AI usage may incur provider charges.

Pi authentication does not configure the separate classification endpoint: supply
its vision API URL, model, and API key in **Model settings**. Classification uses
that API; OCR is the only app-owned optional local model.
Embedded PDF text is the default extraction route; local OCR setup is optional
and is not installed by this command.

[Installation options, troubleshooting, and removal](docs/source-install.md)

## Update

In **Model settings → App updates**, choose **Update** to check GitHub without closing the app. If a compatible update is available, choose **Update and restart** after finishing your work. For older installations and interrupted updates, see [source installation](docs/source-install.md#update-the-public-installation).

## Uninstall

### Uninstall RecordPrep

Close RecordPrep, then run:

```bash
"$HOME/.local/bin/recordprep-uninstall" --purge
```

Review what will be deleted, then press **Enter** once to uninstall (or **Ctrl+C** to cancel). No paths to type. Personal profiles, case documents, Pi and shared packages stay. Then use **Install** to fetch the current `main`. For an earlier partial removal, see [removal](docs/source-install.md#removal).

### Uninstall Pi

Run its official installer and choose **Uninstall Pi**:

```bash
curl -fsSL https://pi.dev/install.sh | sh
```

Pi may also serve other apps; removing it disables their Pi features, including
RecordPrep’s AI preparation. Pi credentials and saved sessions are retained.

## Get started

Launch **RecordPrep** from your applications menu or run `recordprep`. Open
**Model settings** to select the shared Pi model and configure the separate classification endpoint.

Choose a preparation profile, then select PDFs for a new bundle or choose an
existing case bundle. Run the pipeline or use **Resume** to continue prepared
work without resetting it. The fixed bottom bar keeps **Run through** and
**Run/Resume/Stop** available while browsing steps. **Activity** below the steps
opens its details when work starts; **Show details** also reveals current-session output.
Open the resulting bundle in Focus. For older bundles, choose **Record Context → Identify page furniture → Run this step** to improve cross-page quotation searches. [Review and limits](docs/page-furniture.md)

Customize the bundled **California Juvenile Dependency** or **California Criminal Law**
profile, or use either as a starting point. See the [user guide](docs/workflow.md).

AI preparation may send record text and page images to configured providers.
Review their confidentiality terms before using sensitive records, and verify
generated work against the original record.

## License

See [LICENSE](LICENSE).

**Recommended Agent model:** the latest DeepSeek Flash model via the Fireworks API.
