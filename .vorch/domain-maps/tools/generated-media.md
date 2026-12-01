# Generated Media Tools

Task-gated reference for the Agent-facing `generate_video` and `generate_music` Tools.

## Contract

Frame and source images and the output directory are preflighted together before generation.

Both Tools are always registered and use a configured Task Model at execution time. They have flat open provider schemas whose unknown arguments follow the shared dispatch rule (`tools.md` -> Unknown fields), structured success results with an absolute model-facing path, media type, and byte size, and no implicit provider fallback. Music results add the audio `transcript` and `model_reply` (its text beside the audio) when non-empty. Definition Profiles are derived from stable configured-Model facts: `generate_video` builds its schema from `VideoService.generation_profile()` (`generate_video_parameters`, `model_tasks/media-profiles.md`): `duration` as an integer enum, or `minimum`/`maximum` for contiguous seconds; `aspect_ratio` and `resolution` as string enums; `generate_audio` and the frame positions only when offered; `size` and `seed` stay in Settings. `generate_music` exposes `source_images` only for a Model with image input.

Local frame/reference files are resolved against the Run's effective cwd and uploaded only when the Agent supplies the corresponding argument. They go through the shared local image checks of the image Tools (`core/tools/_image_inputs.py`, see `tools/image.md`): `file:` URLs become paths, web and `data:` addresses fail with `invalid_arguments`, folders fail with `image_read_error` and missing files with `image_not_found`. For `source_images`, candidates for a bad entry are listed in place. Only a single requested file with one suggestion gets a ready-to-use list. `first_frame`/`last_frame` suggestions use one path string. Output directories use the caller-owned generated-media policy: an explicit path wins; otherwise Identity Agent calls (also in a Working Project) use `<Workspace>/<kind>-gen/`, while Project Agent calls use `<effective cwd>/<kind>-gen/`; the `output_dir` descriptions name the default `video-gen`/`music-gen` folder, and missing folders are created. Files use generated ids and exclusive creation so existing workspace files are never overwritten.

Dialects (owner argument normalizers): `start_frame`, `start_image`, `first_frame_image` -> `first_frame`; `end_frame`, `end_image`, `last_frame_image` -> `last_frame`; `source_image`, `input_image(s)`, `reference_image(s)`, `image_path(s)` -> `source_images` (one string or path object becomes a list); `output_directory`, `out_dir`, `save_dir`, `output_folder` -> `output_dir`; a `duration` of `"6s"` or `"6 seconds"` -> `6`. Empty optional strings (`output_dir`, frames, `resolution`, `aspect_ratio`) count as omitted, and a whitespace-only `output_dir` uses the default folder.

For music, an empty reference selection requests a prompt-only track. Entries in a supplied reference list must each name an image. Separate fields for lyrics, duration (including `length_seconds`), production, voice or other musical choices are refused before generation, with guidance to put their values in `prompt`. Short text and false flags can change the track just as much as long lyrics.

Under Permission Rules frame and reference images are read-checked and an explicit `output_dir` or a default folder inside a Working Project is write-checked before the Task Model is called; the Workspace default folder is write-checked too (as `generate_image`, `tools/image.md`).

Requested frame and reference images are recorded via `ToolContext.add_display_media` as sources, and a successful call records the written file, so the Tool row gallery can present the output and its sources (see `tools/display.md`).

Failures keep their Task codes (`_media_failure`), worded by `core/tools/_media_failures.py` (`tools/image.md` -> Agent-facing text): a refusal is `generation_refused` with the shared refusal wording; a video job that was accepted but did not finish or download is `provider_outcome_unknown` with the job-id wording; other unknown video outcomes use the shared outcome-unknown wording. An unknown Music outcome asks the user whether to incur a possible second charge; `provider_error` uses the shared Provider wording; a configuration error uses the shared unavailable wording that names the Settings place; an unoffered per-call choice or frame, and `source_images` for a Music Model without image input (`MusicOptionError`), is `invalid_arguments` with a message that starts `Nothing was generated.` and names the valid values or the field to omit for prompt-only generation or the need for an image-capable Music Model; output folder and save failures use `output_failure_message`. Music reference files that fail during content loading retain their typed image error, source and next step. All of them set `retryable: false` except retryable Provider errors. A missing `prompt` fails with an example prompt.

## Ownership

Tool definitions, display metadata, result shaping, failure projection, and registration live together in `core/tools/media_generation.py`; argument dialects and local image checks come from `core/tools/_image_inputs.py`. Tests: `tests/core/tools/test_media_generation.py`. Task-specific capability validation, external requests, and artifact writes remain in `core/model_tasks`; do not duplicate them in Tool handlers.

## Agent-facing text

`core/tools/media_generation.py` descriptions and parameters (failure wording: `tools/image.md` -> Agent-facing text):

| Text | Reason |
|---|---|
| `Generate a video from a text prompt and save it as a local file.` / `Generate a music track ...` | Names the outcome, a saved file, so the Agent reports the path instead of describing an unseen video or track. |
| `source_images` (music): `Local images to use as references for the track. ... Omit to generate from the prompt alone.` | Role and omit rule; the earlier `Optional ...` gave no decision. |
| `prompt` (video): `The text prompt for the video. Be specific and concrete: name the subject and its appearance, the action and how it unfolds over the clip, the setting, the shot and camera movement (for example ...), lighting, mood, and the visual style (for example ...). Keep the action to what fits in the clip's length.` | Same pattern as the image prompt; adds what only video has: action over time, shot and camera movement, and a clip of a few seconds that cannot hold a whole story. |
| `For a video with audio, describe the sound too: spoken lines in quotes with who says them, sound effects, and ambient sound or music.` | Audio Models render dialogue and sound from the prompt; without it Agents describe only the picture. `_AUDIO_PROMPT_SENTENCE`: only profiles with `generate_audio` carry it. |
| `Detailed prompts produce markedly better videos than short vague ones.` / `... better music ...` | Same reason as the image prompt. |
| `With a first_frame, describe in prompt what happens from that image on rather than the image itself.` (`first_frame`) | The frame already fixes the look; the prompt has to carry the motion. On `first_frame`, so it disappears with the field. |
| `prompt` (music): `Describe genre, mood, tempo (e.g. 90 BPM), instruments, production and structure.` / `Specify the voice and language or ask for an instrumental.` | These choices steer the generated track through the prompt. Without the vocal choice an instrumental request can become a song. |
| `For sung lyrics, include the full text with section labels such as [Verse] and [Chorus].` | Carries the words the user wants sung and preserves their sections without prompting the Agent to invent lyrics for wordless vocals. |
| `first_frame`: `Local image to start the video with. Relative paths start at the working directory. ... Omit to start from the prompt alone.` / `last_frame`: `Local image to end the video with. ... Omit to let the model choose the ending.` | Role, path base and an omit rule; without the omit rule weak Models fill every field. |
| `output_dir`: `Folder for the generated video, created if missing; relative paths start at the working directory. Omit to use the default video-gen folder.` | Weak Models fill `output_dir`; the sentence says omission is fine and where files go. |
| Music `output_dir`: `Destination folder, created if missing. Relative paths start at the working directory. Omit for music-gen in your Workspace, or in the working directory for a Project Agent.` | An Identity Agent working in a Project has different bases for an explicit relative folder and the default. |
| `Nothing was generated. Include the values of ... in prompt` | A separate lyric, duration or vocal choice must not be discarded while a billed track is generated. |
| `Nothing was generated. Image ...` | Distinguishes a local reference-file error before the request from an uncertain Provider outcome. The image loader names the offending file and how to correct it. |
| `If the images are required, ask the user to choose a Music generation model that accepts images.` / `Omit source_images only for a track based on the prompt alone.` | Preserves a reference the user requires when the configured Model cannot read it. |
| `No track was saved. The provider may already have generated and billed it. Tell the user and ask whether to start another generation at new cost.` | The Provider can have created the track after the stream broke. A second billed generation needs the user's decision. |
| `duration`: `Length in seconds. Omit to use the default.` | The schema carries the offered seconds; the unit is not visible from an integer enum. |
| `aspect_ratio`, `resolution`: as in `generate_image` | One wording for the same choice across media Tools. |
| `generate_audio`: `true to generate audio with the video, false for a silent video. Omit to use the default.` | States what each value produces. `audio` covers speech and effects; `soundtrack` read as music only. |
