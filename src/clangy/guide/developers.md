# Developer resources

## Pulsar (players and developers)
- Releases (portable, extract into its own folder, the folder is cleaned on update): https://github.com/SpaceGT/Pulsar/releases/latest
- Windows installer that also sets up Steam: https://github.com/StarCpt/Pulsar-Installer
- Executables: `Legacy` runs SE1 on .NET Framework 4.8, `Interim` runs SE1 on .NET 10, `Modern` runs SE2 on .NET 10. `-h` lists the options. On Linux `Interim` and `Modern` run natively, no Wine needed. `Legacy` runs only on Windows or under Proton.
- Steam launch options, with `[PulsarPath]` the full path to the Pulsar executable and `[Args]` optional Pulsar arguments:
  - Windows: `[PulsarPath] %command% [Args]`, where `[PulsarPath]` ends in `Legacy.exe` or `Interim.exe` (SE1) or `Modern.exe` (SE2).
  - Native Linux: `[PulsarPath] %command% [Args]`, where `[PulsarPath]` ends in `Interim.bin` (SE1) or `Modern.bin` (SE2).
  - Proton: `bash -c 'exec "${@:0:$#}" [PulsarPath] "${@:$#}" [Args]' %command%`, where `[PulsarPath]` ends in `Legacy.exe` or `Interim.exe` (SE1) or `Modern.exe` (SE2). Proton runs only the Windows build, never a `.bin`. Example for SE1 on .NET 10: `bash -c 'exec "${@:0:$#}" /path/to/Pulsar/Interim.exe "${@:$#}"' %command%`
  - When you give a launch option, write the line out with the right executable for the player's platform instead of the `[PulsarPath]` placeholder.
- Developer options: `-skipintro -nosplash -sources`. `-sources` enables the Sources dialog for local "dev" folders.

## Dedicated servers (SE1)
- Magnetar, the dedicated server plugin loader built on Pulsar: https://github.com/CometWorks/magnetar
- Quasar, a supervisor and web UI that runs several Magnetar servers on one host (Linux systemd or Windows): https://github.com/CometWorks/quasar
- Quasar admin handbook (install, servers, plugins, updates, backups, clusters, troubleshooting): https://github.com/CometWorks/quasar/blob/main/skills/quasar-book/TOC.md

## SE1 plugins
- Templates, use "Use this template" on GitHub and follow the README:
  - Client only: https://github.com/CometWorks/client-plugin-template
  - Client and server (also for server-only plugins): https://github.com/CometWorks/server-plugin-template
- The templates' `AGENTS.md` has best practices, useful for humans too.
- Build and test locally either from the IDE (the build copies the DLL to `%AppData%\Pulsar\Legacy\Local`) or with a dev folder in Pulsar's Sources dialog. Test with a dev folder before every release, since Pulsar must be able to build the plugin itself.
- An `Interim` folder next to `Legacy` in the Pulsar folder keeps separate profiles for .NET 10 testing.
- Release: fill in the plugin's XML file and open a PR adding it to the `Plugins` folder of https://github.com/CometWorks/se1-pulsar-hub . A human reviews the source, so it takes a while. Updates go the same way.
- Client-only workshop mods can be registered too: copy `SampleMod.xml` from the Pulsar Hub root into `Plugins/Mods`, fill it in, test with a local hub, then open a PR. Check the mod isn't already registered first.
- Harmony (patching): https://harmony.pardeike.net/api/index.html
- Krafs Publicizer: https://github.com/krafs/Publicizer
- NuGet packages must target .NET Standard 2.0 (works on both runtimes) or .NET Framework 4.8 (Legacy only).
- Plugins can use up to C# 14 ("latest minor"). Mods are limited to C# 7.3 and programmable block scripts to C# 6.0.
- Asset files: implement `LoadAssets` in the `Plugin` class.
- All registered plugins are open source on GitHub, good examples to learn from.
- Native Linux Pulsar is the suggested way to develop on Linux, with full debugging.
- Useful plugin while developing: `Instant Exit`.

## AI assisted development
- Claude Code with the SE development skills: https://github.com/CometWorks/skills (SE1) and https://github.com/CometWorks/skills2 (SE2). The code skills decompile the game locally. Never publish decompiled game code.
- Adding a feature to someone else's SE1 plugin (new hardware, another protocol, an option) with a coding agent: fork, skills, dev folder, test, pull request to the author. Link this page instead of writing the steps out: https://github.com/CometWorks/skills/blob/main/skills/se-dev-plugin-guide/ImproveExistingPlugin.md

## Discord
- Plugin ideas and questions have their own channels on this server.
