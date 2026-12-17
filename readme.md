# Intersight SEL Bridge

This Python script interacts with the Cisco Intersight API to collect and download System Event Logs (SEL) from servers managed by Intersight or operating in standalone mode. It can be used from the command line or through a simple web GUI.

![ISB](./misc/img1.png)

## Key Features

- Retrieve a list of servers managed by Intersight.
- Fetch server settings.
- Trigger SEL collection for the servers.
- Download the generated SEL files to a local directory.
- Command line with a server name, a server MOID or all servers at once.
- Web GUI listing every server accessible with the API key: search, sort, collect, view and download the SEL, with bulk collection.
- Every collection is archived with a timestamp (JSON db), so previous SEL of the same server can be viewed again.
- SEL viewer with coloring (date, source, event type, message by severity) and a summary (first/last date, number of events per severity and per source).

## Prerequisites

- Python 3.7 or higher
- Cisco Intersight account
- API key for authentication
- Credentials, either on the command line (`-i`, `-a`, `-k`) or in a `.env` file with the following variables:
  - `INTERSIGHT_URL`: The base URL for the Intersight API.
  - `KEY_ID`: The API key ID.
  - `PRIVATE_KEY`: The path to the private key file.

## Installation

1. Clone the repository:

```
git clone https://github.com/mabuelgh/intersight-sel-bridge.git
cd intersight-sel-bridge
```

2. Install the required dependencies:

```
pip install -r requirements.txt
```

3. (Optional) Create a `.env` file in the root directory and add the following variables:

```
INTERSIGHT_URL=your_intersight_url
KEY_ID=your_api_key_id
PRIVATE_KEY=path_to_your_private_key
```

## Usage

The script has three commands: `list`, `sel fetch` and `gui`. `-i`, `-a` and `-k` are optional when the `.env` file is set, and `-v` gives verbose output.

### Use the web GUI

```
python get_intersight_server_sel.py gui -p 5000 # if .env is set
python get_intersight_server_sel.py gui -i your_intersight_url  -a "your_api_key_id" -k path_to_your_private_key -p 5000 # if .env is not set
```

Then open `http://127.0.0.1:5000`. By default the GUI only listens on the local machine. To make it reachable from other machines (for example on a Linux server), add `--host 0.0.0.0` and open the port in the firewall. The first launch can be longer as the server starts and the server list collection completes.

- The table lists all servers with their name, server profile, user label, model, serial, MOID, number of SEL and date of the last collection. Use the search box to filter and click a column header to sort.
- **Collect** gets a new SEL for one server. Tick several servers and use **Collect SEL (N)** for a bulk collection.
- **View** opens the SEL in a popup, with:
  - a dropdown to choose among the previous SEL archived for the same server,
  - a summary: first and last date, number of events per severity (critical, warning, OK) and per source (CIMC, BIOS, ...),
  - a colored log to ease reading.
- **Download** saves the SEL file of the selected version.

![ISB](./misc/img2.png)

### List the servers

```
python get_intersight_server_sel.py list -i your_intersight_url  -a "your_api_key_id" -k path_to_your_private_key
```

### Collect the SEL from the command line

```
# One server by name, printed on screen (-v) and saved in a chosen file (-o)
python get_intersight_server_sel.py sel fetch -i your_intersight_url -a "your_api_key_id" -k path_to_your_private_key -n SERVER1 -v -o ./sel.txt

# One server by MOID (credentials from .env)
python get_intersight_server_sel.py sel fetch -m <server_moid>

# All servers, one file per server in a chosen directory
python get_intersight_server_sel.py sel fetch --all -d ./SEL_logs
```

The script will:

- Retrieve the list of servers.
- Trigger SEL collection for each server.
- Wait for the SEL files to be generated (up to 3 minutes).
- Download the SEL files to the `SEL_logs` directory (or the one given with `-d`).



## Files

- `SEL_logs/`: SEL files, named `SEL_<server name>_<moid>_<date>_<time>.txt`. A new file is created for each collection, nothing is overwritten.
- `sel_db.json`: JSON db listing every collection per server (date and file), used by the GUI.

## Notes

- The script disables SSL verification for simplicity. Use caution in production environments.
- Only servers managed by Intersight or in standalone mode are listed. Servers managed by UCSM are skipped.
- The severity colors in the viewer are based on keywords in the message (critical, failure, absent, amber, ...) as the SEL has no severity field.
- The web GUI listens on `127.0.0.1` by default (`--host 0.0.0.0` to expose it) and has no authentication.
- Web UI was generated through IA iterative development with human supervision.

## Troubleshooting

- If the host reaches Intersight through a proxy, use `--proxy proxy.example.com:8080` (any command), or set `HTTPS_PROXY` in the environment or in the `.env` file. `http://` is added if no scheme is given. Calls to Intersight time out after 60 seconds instead of hanging.
- If the web GUI does not answer from another machine, check that it was started with `--host 0.0.0.0` (`ss -tlnp | grep 5000`) and that the port is open in the firewall.
- Ensure the `.env` file is correctly configured with valid credentials, or that `-i`, `-a` and `-k` are correct.
- Verify that the private key file path is correct and accessible.
- A `401 Unauthorized` error means the API key does not belong to the Intersight instance given in `-i`, or the key ID does not match the key file.
- If the script fails to download SEL files, check the Intersight API connectivity and credentials, and run with `-v` for details.
- If the SEL is not ready after 3 minutes, the server is reported as an error and the others continue.
- `INTERSIGHT_URL` should be *"intersight.com"* or *"eu-central-1.intersight.com"* or your URL for Intersight Appliance.
