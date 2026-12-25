# MenuAtlas

A standalone Streamlit app and a local Chrome side panel for restaurant menus. No other application or repository is required.

## Read a menu

* **Website** accepts a public menu URL. Browser mode renders scripts, looks for category grids and can inspect product pop-ups. Fast mode handles ordinary HTML and embedded menu data. Server requests are limited to public HTTP and HTTPS, and the cloud reader blocks form submissions and authenticated actions.
* **Chrome capture** imports the JSON saved by the extension. This is useful for menus requiring a delivery address, location or a language selection. Uploading a file sends it to the hosted app for processing. For local-only use, export Excel from the extension. Never upload account credentials or private pages.
* **Saved page** reads a local HTML or JSON export without executing scripts. Providing the original page address resolves relative links.

The Excel file contains Categories, Products and Addons. Match add-on rows to products using Product key. Min and Max apply to each group of options. Blank prices and limits mean unknown. Extra indicates an adjustment and Listed indicates a displayed amount. Check the detail status, currency, row counts and missing photos before importing. Some websites have conditional menus or dynamically generated controls the reader cannot recognize.

## Chrome extension

1. Download MenuAtlas_Chrome.zip and extract it into a permanent folder.
2. Open chrome://extensions in Chrome 116 or later. Enable Developer mode, click Load unpacked and select the folder containing manifest.json.
3. Open a restaurant menu and click the MenuAtlas icon. Choose the location on the website, open a product with options and click Check open product.
4. Close the product, return to the category grid and click Scan this menu. Keep that tab and side panel open. For slow menus, set the loading speed to Slow site. Disable category navigation for a single section.
5. Download Excel on the device or save JSON for review in the web app. Clear removes the captured data from extension session storage.

The unpacked extension source is included in the ZIP. It uses activeTab, scripting, sidePanel and storage. No analytics or remote code is included. The extension reads the current tab on demand and may load same-origin menu links. Captures are held in the current Chrome session. Use a public menu you have permission to read. Check the site first to confirm clicking a product title opens details.

## Run locally

Use Python 3.12 or later. Install the packages in requirements.txt and run `python -m streamlit run app.py` in this folder. Fast mode and saved-page import work without Chromium. Browser mode uses a Chromium executable on PATH named chromium or google-chrome. The Streamlit deployment installs Chromium from packages.txt. No API keys are needed.

