# Thermostat widget

Always-on-top Windows desktop widget for the home heating, run entirely through Home Assistant.

- **Šildymas** – the room's "Rankinė temperatūra" (manual temperature) in Home Assistant: pick the
  temperature, how long (1/2/4/8 h or until a time), optionally a later start and whether to use the AC,
  then press **Įjungti**. Home Assistant sets the Synco gas setpoint and the AC target and puts everything
  back (Auto, old setpoints) when the time is up – also if the PC is off. **+1 h** extends, **Baigti** ends.
- **AIR CON** – the room's air conditioner (HA climate entity): power, temperature, mode, fan.

The widget needs Home Assistant with the `packages/rankine_temperatura.yaml` package.

## Install on a PC

1. Install Python 3 from python.org.
2. Download `thermostat.pyw` and the `icons` folder into one folder.
3. Double-click `thermostat.pyw`.
4. Enter the Home Assistant address and a long-lived access token
   (HA: your profile → Security → Long-lived access tokens → Create token).

Settings and the token are kept per Windows user in `%APPDATA%\ThermostatWidget` (the token encrypted
with Windows DPAPI), never in this folder.

## Room icons

Put a PNG or GIF in `icons` named like the room, for example `tomo_kambarys.png` for "Tomo kambarys". Case, spaces and accents don't matter.

## Releasing an update

1. Change the script.
2. Raise `__version__` near the top of `thermostat.pyw` (for example `2.0.0` to `2.0.1`).
3. Commit and push to `main`.

Every PC checks GitHub when the widget starts. If the version there is higher it replaces the script (keeping `thermostat.pyw.bak`), downloads new or changed icons and restarts.
To turn this off on a PC, add `"auto_update": false` to `%APPDATA%\ThermostatWidget\config.json`.
