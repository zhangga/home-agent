#pragma once

// Copy this file to local_secrets.h (already gitignored) and fill in your local 2.4 GHz Wi-Fi credentials.
#define WIFI_SSID     "YOUR_24G_WIFI_SSID"
#define WIFI_PASSWORD "YOUR_24G_WIFI_PASSWORD"

// Preferred: target Mac mDNS LocalHostName (without ".local"; trailing ".local" is also stripped automatically).
// Find it on your Mac with: scutil --get LocalHostName
// Leave empty ("") to disable mDNS discovery and use MAC_HOST_IP only.
#define MAC_HOST_MDNS "your-mac-hostname"

// Fallback static LAN IP used if mDNS lookup has not resolved yet (or is disabled).
// May be left empty ("") if relying solely on mDNS.
#define MAC_HOST_IP   "192.168.1.100"
#define MAC_UDP_PORT  12345
