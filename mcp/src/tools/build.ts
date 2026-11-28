import { randomUUID } from "node:crypto";

import type { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { discoverServer } from "../config.js";
import { apiRequest } from "../http.js";
import { mustUpload } from "../remote-paths.js";
import { syncProject, type Synced } from "../sandbox-sync.js";
import { reportProgress, type HandlerExtra, type RunningBuild } from "./build-progress.js";
import { strictParams, errorText } from "./helpers.js";


/** What a failed build's answer adds when the sync ran: the checkouts it
 * left out, which the snapshot it sent still lacks (#796 review). */
export function skippedSuffix(synced?: Synced): string {
  return synced?.note ? `\n\n${synced.note}` : "";
}

export function registerBuildTools(server: McpServer): void {
  server.registerTool("build_and_install", {
    description: `Build an app and install it on one or more devices: an Xcode scheme on iOS devices and simulators, or a Gradle project on Android devices and emulators.

ANDROID (a Gradle project: project_path is the build root or a module inside it). Pass variant (e.g. "debug", "stagingDebug"); module defaults to "app". Omit variant to get an error listing the module's variants, then pick one and call again; a name that covers several (a build type on a flavoured app, like "debug") or that is not a variant is refused the same way, before anything builds. Runs the project's own ./gradlew :module:assemble<Variant>, installs the APK on each Android target in parallel (the split matching each device's CPU, or the universal one), and records the build -- its R8 mapping and native libraries -- so its crashes are symbolicated by get_latest_crash without a record_android_build call. quern finds a JDK and the Android SDK itself, since a daemon started from the menu bar does not see your shell's JAVA_HOME or sdkman, and the response names the ones it used (java, android_sdk). Gradle's own daemon stays running between builds, as it does under Android Studio.

When the MACHINE rather than the code stops the build -- no suitable JDK, the toolchain JDK the build asks for, no Android SDK, missing SDK packages or licences, the NDK -- the response has an "environment" list instead of a build: each entry has a kind, a summary, what was found, and options, most direct first. Some options you can apply yourself by calling again: java_home="<a JDK it found>", or gradle_args=[...] (for example a toolchain path) -- except as a client of a remote quern, where both are the server owner's and are refused with 403: tell the user what the owner would need to change. Others -- installing a JDK or SDK package, editing gradle.properties or local.properties -- change the user's machine or project: ask the user before doing them. Never installs or edits anything itself.

A failed build gives Gradle's reason: compile errors with file and line (Kotlin, Java, resources), or what went wrong otherwise. An install refused because the installed app is signed with a different key says so; uninstall_on_signature_mismatch=true uninstalls it first, which ERASES the app's data on that device -- ask the user before passing it. One refused because the installed build has a higher versionCode says so too; allow_downgrade=true installs over it (debuggable builds only) and keeps the data. A release variant with no signing config builds an unsigned APK, which Android will not install: said, with the options. A keystore that is missing or will not open is an environment problem of kind "signing".

Builds often read environment variables (a version suffix from JOB_NAME, a signing password), and a daemon started from the menu bar does not see your shell's exports. The response's env_vars lists the variables the build scripts read and which were unset; pass env={...} to set them for this build.

A long build reports progress while it runs (the Gradle task it is on and the time so far) to a client that asks for progress notifications. On a blind remote quern a client key can't read the build's progress, so it gets only the time so far.

iOS:

Builds once per required architecture — not once per device:
- Physical devices  → generic/platform=iOS        (one build, installed on all physical targets)
- Simulators        → generic/platform=iOS Simulator (one build, installed on all simulator targets)

Both architectures are built concurrently when the target list mixes physical and simulator devices.

On a remote quern (use_remote), give project_path on THIS machine as usual: the project's working tree is sent with git to your own sandbox on that server (untracked files included, nothing in your repository changed) and built there; the answer says what was sent. It needs git here, the project in a git repository, no submodules or Git LFS (a nested checkout in an untracked folder, such as SwiftPM's under build/, is left out and named, not refused), and the server's owner to allow client builds (remote.client_builds), else it says why. A project already on the server is named project_path="sandbox:<repo>/<branch>/<path>". A client key can't pass java_home or gradle_args.

Each checkout builds into its own DerivedData, under builds/ in quern's state directory (~/.quern unless QUERN_STATE_DIR moves it) and keyed by the project's path, scheme and platform -- never Xcode's default, nor another checkout's. So no -derivedDataPath is needed to keep two checkouts of one project, or this build and Xcode's, from colliding.

Handles UDID resolution automatically — pass Quern device UDIDs from list_devices and Quern
will resolve the correct xcodebuild destination format (including CoreDevice UUID → hardware
UDID translation for physical iOS 17+ devices).

If scheme is omitted, returns an error listing all available schemes in the project.
Pick one and call again.

Pre-install check: if the device OS is below the app's MinimumOSVersion, that device is
skipped with a clear error rather than a cryptic installer failure.

Returns per-device install results plus per-architecture build results. Each successful build
is recorded, and the summary names the record: bundle id, version, configuration and every
binary's UUID, which is how a crash report names what it ran. For a device build, dSYMs are kept
too -- made for the app's own code, copied where Xcode or a vendor made one -- for the newest 10
device builds per scheme, so a crash from this build can be symbolicated after later builds
overwrite DerivedData. Each binary's \`dwarf\` is the file inside its dSYM to pass to
\`atos -o\`: one dSYM can cover several binaries, and atos given the bundle resolves nothing.

A failed build names its cause, including failures outside compilation (signing, provisioning).
A project whose Swift package plug-in or macro has not been approved in Xcode is refused by
xcodebuild; the error says so, and skip_plugin_validation=true builds anyway.`,
    inputSchema: strictParams({
      project_path: z.string().describe(
        "iOS: the .xcodeproj, .xcworkspace, or a directory containing one. Android: the " +
        "Gradle build's root (where settings.gradle is) or a module directory inside it."
      ),
      scheme: z.string().optional().describe(
        "iOS/Xcode: the build scheme name. If omitted for an Xcode project, returns an error " +
        "listing available schemes. Ignored for a Gradle project: pass variant instead."
      ),
      udids: z.array(z.string()).optional().describe(
        "Device UDIDs from list_devices. Accepts multiple targets — builds once per " +
        "required architecture and installs in parallel. If omitted, uses the active/auto-detected device."
      ),
      configuration: z.string().optional().default("Debug").describe(
        "iOS/Xcode: build configuration (default: Debug). Ignored for a Gradle project, " +
        "whose variant names the build type."
      ),
      variant: z.string().optional().describe(
        "Android/Gradle: the build variant to assemble, e.g. \"debug\" or \"stagingDebug\" " +
        "(a build type with any flavour before it). Required for a Gradle project."
      ),
      module: z.string().optional().describe(
        "Android/Gradle: the module to build when project_path is the build root (default \"app\")."
      ),
      java_home: z.string().optional().describe(
        "Android/Gradle: a JDK to run Gradle with, typically one an environment problem listed. The server owner's only: a client key of a remote quern is refused."
      ),
      gradle_args: z.array(z.string()).optional().describe(
        "Android/Gradle: extra arguments for gradlew, e.g. one an environment problem suggested. The server owner's only: a client key of a remote quern is refused."
      ),
      uninstall_on_signature_mismatch: z.union([
        z.boolean(),
        z.enum(["true", "false"]).transform((v) => v === "true"),
      ]).optional().describe(
        "Android: if an install is refused because the installed app has a different signing " +
        "key, uninstall it and install again. ERASES the app's data on that device: ask first."
      ),
      allow_downgrade: z.union([
        z.boolean(),
        z.enum(["true", "false"]).transform((v) => v === "true"),
      ]).optional().describe(
        "Android: install over an installed build with a higher versionCode (adb install -d). " +
        "Android allows it for a debuggable build only; the app's data is kept."
      ),
      env: z.record(z.string(), z.string()).optional().describe(
        "Android: environment variables for this Gradle build, e.g. {\"JOB_NAME\": \"ci\"}. " +
        "quern's daemon may not have your shell's exports; the response's env_vars.unset names " +
        "the ones the build scripts read that were not set. Values are never echoed back."
      ),
      skip_plugin_validation: z.union([
        z.boolean(),
        z.enum(["true", "false"]).transform((v) => v === "true"),
      ]).optional().describe(
        "Build even if a Swift package plug-in or macro has not been approved in Xcode " +
        "(adds -skipPackagePluginValidation and -skipMacroValidation). Off by default: " +
        "approving one is a trust decision. A build refused for this says so in its errors."
      ),
    }),
  }, async ({ project_path, scheme, udids, configuration, skip_plugin_validation,
               variant, module, java_home, gradle_args, uninstall_on_signature_mismatch,
               allow_downgrade, env }, extra) => {
    // Our own id for this build, so the progress read back is ours.
    const progressId = randomUUID();
    const stopProgress = reportProgress(extra as HandlerExtra, progressId, async () => {
      const data = (await apiRequest("GET", "/api/v1/device/build-progress",
                                     undefined, undefined, 5000)) as { builds?: RunningBuild[] };
      return data?.builds ?? [];
    });
    // Outside the try: a build that fails after the sync still says what the
    // sync left out (review).
    let synced: Synced | undefined;
    try {
      const body: Record<string, unknown> = { project_path, configuration };
      // On another machine the project is not on the server's disk, and a
      // client key may build only its own sandbox: send it to this key's git
      // sandbox there and build that (#608).
      if (!project_path.startsWith("sandbox:") && await mustUpload(discoverServer())) {
        synced = await syncProject(discoverServer(), project_path);
        body.project_path = synced.project_path;
      }
      if (skip_plugin_validation) body.skip_plugin_validation = true;
      if (variant) body.variant = variant;
      if (module) body.module = module;
      if (java_home) body.java_home = java_home;
      if (gradle_args && gradle_args.length > 0) body.gradle_args = gradle_args;
      if (uninstall_on_signature_mismatch) body.uninstall_on_signature_mismatch = true;
      if (allow_downgrade) body.allow_downgrade = true;
      if (env && Object.keys(env).length > 0) body.env = env;
      if (scheme) body.scheme = scheme;
      body.progress_id = progressId;
      if (udids && udids.length > 0) body.udids = udids;

      // A build answers when it is done, which can be well past fetch's
      // 300s wait for headers; the server bounds it instead, and
      // reportProgress says it is still moving meanwhile.
      const data = await apiRequest(
        "POST",
        "/api/v1/device/build-and-install",
        undefined,
        body,
        "none"
      );

      // Return concise summary on full success, full JSON on any failure
      const resp = data as Record<string, unknown>;
      const sent = synced ? `Sent to the server as ${synced.project_path} ` +
        `(commit ${synced.commit.slice(0, 12)}). ${synced.note ? `${synced.note} ` : ""}` : "";
      if (resp.all_installed && resp.summary) {
        return {
          content: [
            { type: "text" as const, text: sent + (resp.summary as string) },
          ],
        };
      }
      if (synced) resp.synced = synced;

      return {
        content: [
          { type: "text" as const, text: JSON.stringify(data, null, 2) },
        ],
      };
    } catch (e) {
      return {
        content: [
          {
            type: "text" as const,
            text: errorText(e) + skippedSuffix(synced),
          },
        ],
        isError: true,
      };
    } finally {
      stopProgress();
    }
  });

  server.registerTool("record_android_build", {
    description: `Record an Android build so its crashes can be symbolicated. build_and_install records the builds it makes itself; use this for a build made another way: build the variant (./gradlew assembleStagingRelease), then call this with the app module's directory and the variant, right after the build: it records whatever build/ holds, and says when that is more than an hour old.

quern keeps copies of what symbolicating needs, because the next build overwrites them: the APK's package, versionName and versionCode; R8's mapping.txt and its pg_map_id for a minified variant (not kept when the APK's own R8 marker names another mapping); and the unstripped native libraries from merged_native_libs, by the BuildId a tombstone names them by. get_latest_crash then retraces a minified build's Java frames with retrace (Android SDK command-line tools) and resolves native frames with the NDK's llvm-symbolizer. Records follow the same retention as iOS builds: symbols for the newest 10 builds per variant, records for 30 days.

Returns the record and a one-line summary. A variant with no APK output is a 404 that names the variants that were built.`,
    inputSchema: strictParams({
      module_path: z.string().describe(
        "The app module's absolute directory: the one with build.gradle(.kts) and build/, e.g. /path/to/project/app"
      ),
      variant: z.string().describe(
        "The variant built, e.g. stagingRelease, prodDebug"
      ),
    }),
  }, async ({ module_path, variant }) => {
    try {
      const data = await apiRequest("POST", "/api/v1/builds/android/record", undefined,
                                    { module_path, variant }) as Record<string, unknown>;
      return {
        content: [{ type: "text" as const, text: (data.summary as string) + "\n\n" + JSON.stringify(data.record, null, 2) }],
      };
    } catch (e) {
      return {
        content: [{ type: "text" as const, text: errorText(e) }],
        isError: true,
      };
    }
  });
}
