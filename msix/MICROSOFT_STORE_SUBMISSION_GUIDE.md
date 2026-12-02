# Microsoft Store Unlisted Release Guide — Vaani Desktop Tracker (MSIX)

Distributing **Vaani Desktop Tracker** as an **Unlisted MSIX app** via Microsoft Partner Center solves **Windows 11 Error 4551 (*"An Application Control policy has blocked this file"*)** permanently at **₹0 cost**:

- Microsoft Partner Center registration is **free (₹0 in India)**.
- Microsoft signs your uploaded `.msix` package with **Microsoft's own Store certificate**, so every Windows 11 PC passes **Smart App Control** and **SmartScreen** automatically.
- Setting discoverability to **Unlisted (Direct link only)** keeps the app hidden from public Store searches — only employees with your direct link (hosted on `https://vaaniapp.co.in/app/download/`) can view and install it.

---

## Step 1: Create a Free Microsoft Partner Center Account & Reserve App Name

1. Sign in at **https://partner.microsoft.com/dashboard** using your company Microsoft account.
2. Enroll in the **Microsoft Store developer program** (free individual or company account — **₹0**).
3. Go to **Apps and games → + New product → MSIX or PWA app**.
4. Reserve the app name: **`Vaani Desktop Tracker`** (or e.g. `Vaani CRM Desktop Tracker` if taken).
5. In the left menu, open **Product management → Product Identity** and copy these **3 exact values**:
   - **`Package/Identity/Name`** (example: `12345VaaniCRM.VaaniDesktopTracker`)
   - **`Package/Identity/Publisher`** (example: `CN=A1B2C3D4-E5F6-7890-ABCD-1234567890EF`)
   - **`Package/Properties/PublisherDisplayName`** (exact string shown in Partner Center)

---

## Step 2: Paste Your Partner Center Identity & Build the Store `.msix`

1. Open `msix/msix_config.json` and replace `identity_name`, `publisher`, and `publisher_display_name` with the exact 3 strings from Step 1:
   ```json
   {
     "identity_name": "PASTE_PACKAGE_IDENTITY_NAME_HERE",
     "publisher": "CN=PASTE_PUBLISHER_GUID_HERE",
     "publisher_display_name": "PASTE_PUBLISHER_DISPLAY_NAME_HERE",
     "display_name": "Vaani Desktop Tracker",
     "version": "1.1.0.0",
     "architecture": "x64"
   }
   ```
2. Run the automated MSIX builder from the `vaani-tracker` folder:
   ```powershell
   .\.venv\Scripts\python.exe scripts\build_msix.py --rebuild-exe
   ```
3. This outputs your Store-ready package at:
   - `dist\VaaniTracker-1.1.0.0-x64-store.msix`
   - *(Do **not** self-sign this file — Partner Center signs it with Microsoft's official Store certificate during ingestion.)*

---

## Step 3: Submit as an Unlisted App in Partner Center

In Partner Center, start a new submission and complete these sections:

### 1. Pricing and availability
- **Markets:** India (or All markets).
- **Visibility / Discoverability:** Choose **Make this product available but not discoverable in the Store → Anyone with a direct link** (**Unlisted**).
- **Pricing:** Free (**₹0**).

### 2. Properties
- **Category:** Business (or Productivity).
- **Privacy policy URL:** `https://vaaniapp.co.in/` *(or your dedicated privacy page URL)*
- **System requirements:** Windows 10 version 1809 (`10.0.17763.0`) or higher, 64-bit (`x64`).

### 3. Age ratings
- Complete the quick IARC questionnaire (Business/Utility app, no user-generated public content → **3+ / Everyone**).

### 4. Packages
- Upload **`dist\VaaniTracker-1.1.0.0-x64-store.msix`**.
- Verify Partner Center detects **Windows 10/11 Desktop (x64)** cleanly.

### 5. Store listings (English)
- **Description:**
  > Vaani Desktop Tracker is the official Windows companion app for authorized Vaani CRM employees. Sign in with your Vaani CRM credentials or a 6-character pairing code to synchronize work shifts, idle breaks, and admin-managed activity summaries directly with your organization's Vaani CRM workspace. No screenshots, keystrokes, clipboard data, or browser URLs are ever collected.
- **App Icon & Artwork:** Upload `msix/store_listing/StoreIcon_300x300.png` (300×300) and `msix/store_listing/StorePoster_1920x1080.png` (1920×1080) plus 1–2 screenshots of the Light-theme dashboard.

### 6. Submission options (IMPORTANT — Required for `runFullTrust`)
- **Restricted Capability Justification (`runFullTrust`):**
  > Vaani Desktop Tracker is a Win32 desktop productivity application packaged as MSIX for authorized employees of organizations using Vaani CRM (https://vaaniapp.co.in). It requires `runFullTrust` to run as a Windows system tray utility, query local keyboard/mouse idle duration (`GetLastInputInfo`), detect the foreground process executable name (`.exe` only, no window titles or screenshots), protect employee credentials with Windows DPAPI, and run cleanly at Windows startup via `windows.startupTask`.
- **Notes for Certification:**
  > This is an unlisted internal business companion app for authorized employees of Vaani CRM. Provide a temporary demo/reviewer employee username & password (with `desktop_tracking_enabled=True` in Vaani CRM) so Microsoft certification reviewers can verify sign-in and dashboard rendering cleanly.
  >
  > Example:
  > - Server URL: `https://vaaniapp.co.in` (pre-configured automatically)
  > - Reviewer Username: `<create temporary reviewer user in CRM>`
  > - Reviewer Password: `<password>`

Click **Submit to the Store**! Certification typically completes in **1–3 business days**.

---

## Step 4: Publish the Direct Store Install Link on `vaaniapp.co.in/app/download/`

Once certified, Partner Center gives you a direct Store URL (e.g., `https://apps.microsoft.com/detail/<PRODUCT_ID>`).

1. Add that Store link as the primary **"Install via Microsoft Store (Recommended — Windows 11)"** button on `https://vaaniapp.co.in/app/download/`.
2. Employees on **any Windows 11 PC — even with Smart App Control ON** — click the link, click **Install** in Microsoft Store, and receive automatic background updates for every future release!
