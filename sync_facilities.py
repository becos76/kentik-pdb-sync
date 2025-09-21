#!/usr/bin/env python3
import os
import sys
import time
import httpx
import argparse
import json
import yaml
from rich.console import Console
from rich.table import Table
from rich import box
from dotenv import load_dotenv

console = Console()
load_dotenv()

PDB_API = "https://peeringdb.com/api"
KENTIK_API = os.getenv("KENTIK_SITE_API")
KENTIK_EMAIL = os.getenv("KENTIK_EMAIL")
KENTIK_TOKEN = os.getenv("KENTIK_TOKEN")


KENTIK_HEADERS = {
    "Content-Type": "application/json",
    "X-CH-Auth-Email": KENTIK_EMAIL,
    "X-CH-Auth-API-Token": KENTIK_TOKEN,
}

RETRIES = 3
WAIT = 2  # seconds


def print_error(message, fatal=False):
    ''' Print error message '''
    if fatal:
        console.print(f"\n[red][b]Fatal Error: {message}[/b][/red]\n")
        sys.exit(1)
    else:
        console.print(f"\n[red][b]Error: {message}[/b][/red]\n")

def print_warning(message):
    ''' Print warning message '''
    console.print(f"\n[yellow][b]Warning: {message}[/b][/yellow]\n")

def retry_after(resp, default_wait):
    ''' Extract wait time from Retry-After header, fallback to default.'''
    if "Retry-After" in resp.headers:
        try:
            return int(resp.headers["Retry-After"])
        except ValueError:
            # Sometimes it's a date instead of seconds → fallback
            return default_wait
    return default_wait

client = httpx.Client(timeout=15, follow_redirects=True)

def http_get_with_retry(url, headers=None, retries=RETRIES, backoff=WAIT):
    ''' HTTP GET with retries '''

    for attempt in range(retries):
        try:
            resp = client.get(url, headers=headers)
            if resp.status_code == 429:
                wait_time = retry_after(resp, backoff * (2 ** attempt))
                print_warning(f"Rate limited. Retrying after {wait_time} seconds...")
                time.sleep(wait_time)
                continue
            resp.raise_for_status()
            return resp.json()
        
        except httpx.HTTPStatusError as e:
            print_error(f"HTTP {e.response.status_code} for {url}: {e.response.text}")
        except httpx.RequestError as e:
            wait = backoff * (2 ** attempt)
            print_warning(f"Request error {e}. Retrying in {wait}s...")
            time.sleep(wait)
    print_error(f"Failed to GET {url} after {retries} attempts", fatal=True)

def http_post_with_retry(url, headers, payload, retries=RETRIES, backoff=WAIT):
    
    for attempt in range(retries):
        try:
            resp = client.post(url, headers=headers, json=payload)

            if resp.status_code in (429, 500):
                wait = retry_after(resp, backoff * (2 ** attempt))
                print_warning(f"{resp.status_code} on POST. Retrying in {wait}s...")
                time.sleep(wait)
                continue

            resp.raise_for_status()
            return resp.json()

        except httpx.RequestError as e:
            wait = backoff * (2 ** attempt)
            print_warning(f"Request error {e}. Retrying in {wait}s...")
            time.sleep(wait)

    print_error("POST failed after retries", fatal=True)


def fetch_pdb_facilities(asn_list):
    ''' Fetch facilities from PeeringDB for a given ASN '''
    try:
        netfacs = http_get_with_retry(f"{PDB_API}/netfac?net__asn__in={','.join(map(str,asn_list))}")
        # console.print(netfacs["data"])
    except Exception as e:
        print_error(f"Failed to fetch facilities for ASN {asn_list} from PeeringDB: {e}", fatal=True)
        return []
    if not netfacs.get("data"):
        print_warning(f"No PeeringDB facilities found for ASN {asn_list}")
        return []
    else:   
        fac_list = set([fac.get("fac_id") for fac in netfacs["data"]])
        try:
            facs = http_get_with_retry(f"{PDB_API}/fac?id__in={','.join(map(str,fac_list))}")
            if not facs.get("data"):
                print_warning(f"No PeeringDB facility details found for ASN {asn_list}")
                return []
            return facs["data"] 
        except Exception as e:
            print_error(f"Failed to fetch facility details from PeeringDB: {e}", fatal=True)
            return []
    
def fetch_kentik_sites():
    ''' Fetch Kentik Sites '''
    try:
        sites = http_get_with_retry(KENTIK_API, headers=KENTIK_HEADERS)
        if not sites.get("sites"):
            print_warning("No Kentik Sites found")
            return []
        return sites["sites"]
    except Exception as e:
        print_error(f"Failed to fetch Kentik Sites: {e}", fatal=True)
        return []

def site_payload_from_facility(fac):
    ''' Build Kentik Site payload from PeeringDB facility - Default to DC type'''
    payload = {
        "site": {
            "title": fac["name"],
            "lat": fac.get("latitude") or 0.0,
            "lon": fac.get("longitude") or 0.0,
            "postalAddress": { 
                "address": fac.get("address1")+", "+fac.get("address2") if fac.get("address2") else fac.get("address1",""),
                "city": fac.get("city", ""),
                "region": fac.get("state",""),
                "country": fac.get("country",""),
                "postalCode": fac.get("zipcode","")
            },
        "type": "SITE_TYPE_DATA_CENTER",    
#       "peeringdbSiteMapping": "" -- Kentik is not exposing this field yet, it is always empty even if set via UI
        }
    }
    return payload

def find_kentik_match(fac, kentik_sites):
    ''' Find matching Kentik Site by strictly by name - could extend to other fields later '''

    for site in [site["title"] for site in kentik_sites]:
        if site.lower() in fac["name"].lower():
            return site
    else:
        return None

def create_kentik_site(payload):

    try:
        return http_post_with_retry(KENTIK_API, KENTIK_HEADERS, payload)
    except Exception as e:
        print_error(f"Failed to create site {payload['site']['title']}: {e}")
        

def sync_asn_facilities(asn_list, dry_run=True, allow_delete=False):
    ''' Sync facilities for a given ASN '''
    
    console.print(f"[bold cyan]========== Syncing for ASN(s) {asn_list} ==========[/bold cyan]")
    pdb_facs = fetch_pdb_facilities(asn_list)
    
    #console.print(pdb_facs)
    # console.print([fac["name"] for fac in pdb_facs])
    # if pdb_facs:
    #    console.print([fac["name"] for fac in pdb_facs])

    kentik_sites = fetch_kentik_sites()
    console.print(f"Fetched {len(kentik_sites)} Kentik Sites")
    # console.print(kentik_sites)

    changes = {"created": [], "updated": [], "deleted": [], "unchanged": []}
    matched = set()

    # Compare facilities
    for fac in pdb_facs:
        payload = site_payload_from_facility(fac)
        # console.print(payload)
        match = find_kentik_match(fac, kentik_sites)
        # console.print(f"Match for {fac['name']}: {match}")

        if not match:
            changes["created"].append(fac["name"])
            console.print(f"[green]Facility {fac['name']} will be created in Kentik[/green]")
            if not dry_run:
                create_kentik_site(payload)
        else:
            matched.add(match)
            # Check if update is needed - for simplicity, we only check the title here
            existing_site = next((site for site in kentik_sites if site["title"] == match), None)
            if existing_site and existing_site["title"] != payload["site"]["title"]:
                changes["updated"].append(existing_site["title"])
                console.print(f"[yellow]Facility {fac['name']} will be updated for Kentik Site: {existing_site['title']} [/yellow]")
                if not dry_run:
                    # update_kentik_site(existing_site["id"], payload)
                    pass
            else:
                changes["unchanged"].append(fac["name"])
                console.print(f"[blue]Facility {fac['name']} is unchanged[/blue]")
        
    # Handle deletions
    for name in set([site["title"] for site in kentik_sites]) - matched:
        changes["deleted"].append(name)
        console.print(f"[red]Facility {name} will be deleted from Kentik[/red]")
        if not dry_run and allow_delete:
            # delete_kentik_site(site_id)
            pass

    # Summary
    table = Table(title=f"Summary")
    table.add_column("#")
    table.add_column("Action")
    table.add_column("Count")
    i = 1
    for action in ["created", "updated", "deleted", "unchanged"]:
        table.add_row(str(i), action, str(len(changes[action])))
        i += 1
    console.print(table)
    return changes

def write_output(results, fmt, filename):
    ''' Write results to file '''
    pass

def main():
    ''' Main Function '''
    import argparse

    parser = argparse.ArgumentParser(description="Sync PeeringDB facilities with Kentik Sites")
    parser.add_argument("--asns", type=str, required=True, help="Single ASN or comma separated ASNs to sync")
    parser.add_argument("--dry-run", action="store_true", help="Preview only")
    parser.add_argument("--delete", action="store_true", help="Allow deletion of sites")
    parser.add_argument("--output-file", type=str, default="results", help="Save results to file")
    parser.add_argument("--output-format", choices=["json", "yaml"], default="json", help="Output format")
    args = parser.parse_args()
    
    # Build ASN list
    asn_list = [int(a.strip()) for a in args.asns.split(",") if a.strip().isdigit()]
    if not asn_list:
        console.print("\n[red][b]Error building the ASN list\n[/b][/red]")
        parser.print_help()
        sys.exit(1)   
    
    # console.print(f"\n[green]Syncing for ASNs: {asn_list}\n[/green]")
    results = {}
    changes = sync_asn_facilities(asn_list, dry_run=args.dry_run, allow_delete=args.delete)
    # results[asn] = changes

    console.print(changes)

    if args.output_file and args.output_format:
        write_output(results, args.output_file, args.output_format)




if __name__ == "__main__":
    if not KENTIK_EMAIL or not KENTIK_TOKEN or not KENTIK_API:
        print_error("Missing KENTIK_EMAIL or KENTIK_TOKEN or KENTIK_SITE_API environment variables", fatal=True)
    try:  
        main()
    finally:
        client.close()