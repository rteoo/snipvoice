# Windows release preparation

## Current candidate: v1.5.0

Use the **Desktop bundles** workflow to build the stable candidate with the
approved native dependencies. Record the exact revision and SHA-256 of each
installer and portable archive that will be distributed.

Before publication, merge the reviewed metadata, build the exact candidate
revision, verify installer/ZIP checksums and bundled probes, then scan and
smoke-test the candidate installer on Windows. Verify macOS bundle checks
separately, including launch on a supported Mac and a synthetic Keychain
create, replace, and delete check. For the Windows installer, verify an
upgrade from the previous release preserves settings and recordings and
that new installations start with local summaries selected.

## Stable release helper

Set the clean FFmpeg evidence directory first:

```powershell
$env:SNIPVOICE_FFMPEG_COMPLIANCE_DIR = 'C:\path\to\compliance'
.\prepare-release-windows.ps1 -Tag v1.5.0 -DryRun
.\prepare-release-windows.ps1 -Tag v1.5.0
```

The helper requires matching source/runtime, installer, and bundle-workflow
version/channel metadata, then clean `main` at `origin/main`. It runs unittest,
preserves the compliance manifest/native capture/runtime probes in the existing
builders, and hashes the Windows installer. macOS capture, signing, notarization,
and release publication remain external gates.
