# Grand Theft Walk

![Grand Theft Walk gameplay](assets/grand_theft_walk_gameplay.webp)

A live walk through GTA III, Vice City, San Andreas, GTA IV, and GTA V. Twitch chat can steer, switch cameras, or tune the radio.

[Watch on Twitch](https://www.twitch.tv/grandtheftwalk)

## Chat controls

| Try | What it does |
| --- | --- |
| `!walk` / `!stop` | Start or stop walking |
| `!left` / `!right` | Turn the walker |
| `!forward 3` / `!back 3` | Walk forward or backward for three seconds |
| `!up` / `!down` / `!center` | Adjust or level the view |
| `!camera` / `!jump` | Switch between first and third person, or jump |
| `!radio next` / `!song` | Change the station or check what's playing |
| `!respawn` | Start a respawn vote |
| `!info` | Check the location, in-game time, weather, and stream status |

Commands vary by game. Type **`!help`** for the current list or **`!help radio`** for details on a command.

## How the stream works

- **Walking** · Explores new areas, remembers where it’s been, and tries to recover when stuck.
- **Chat** · Controls movement, camera, and radio. Viewers vote on destinations and respawns.
- **Broadcasts** · Runs scheduled sessions and switches OBS between countdowns, gameplay, and breaks.
- **Clips** · Can post Twitch clips to Bluesky and Threads.
- **Local controls** · Runs chat commands in a browser and maps the walker’s position, recent route, and covered ground.

## Technical overview

- **Sessions.** Selects the scheduled game and coordinates game, chat, and OBS readiness.  
  [Launcher](grand_theft_walk/streaming/launch.py) · [Game profiles and backends](grand_theft_walk/games/)
- **Navigation.** Plans pedestrian routes, tracks visited cells, and recovers from stalls.  
  [Controller](grand_theft_walk/core/controller.py) · [Navigation graph](grand_theft_walk/core/navigation.py) · [Exploration tracker](grand_theft_walk/core/exploration.py)
- **Chat.** Parses commands, checks game capabilities, and tallies mission votes.  
  [Command handlers](grand_theft_walk/chat/bot.py) · [Mission voting](grand_theft_walk/core/missions.py)
- **Broadcast.** Configures OBS scenes and countdowns and publishes Twitch clips.  
  [OBS configuration](grand_theft_walk/streaming/obs.py) · [Clip publishing](grand_theft_walk/streaming/social.py)
- **Local panel.** Runs chat commands in a browser and maps the walker’s route and coverage.  
  [Web routes](grand_theft_walk/chat/dev.py) · [Map UI](grand_theft_walk/chat/templates/dev_control.html)
