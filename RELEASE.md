# Release: 0.13.2 (a face a few px into the caption band no longer fails its setup)

For humanitylabs-org/wizard-os#1343 (a bug fix, on for everyone). Trickster #3's restyle was refused because DeFleur
failed the x 1401 setup (32.7 s) for one reason: in 1 of 72 samples the face box plus its 15% margin reached 6 px into
the caption band at crop zoom 0.92. The crop was planned with the MEDIAN face's margin and each sample checked with its
OWN margin, so when he leaned in (a taller face box) the plan had left no room for it.

- **Planned as checked.** When the first crop leaves some face's own margin under the captions, `face_audit.plan_crop`
  plans again with each face box's own margin (moving the zoom and offset). A setup whose first crop already cleared
  every face keeps exactly that crop.
- **A few px in a handful of samples is accepted.** When no fixed crop clears every sample, the crop that keeps every
  face inside and leaves the least under the captions is used, and the setup passes when at most 10% of its sampled
  faces (at least one) reach at most 24 px of the 1920 px output into the band (`BAND_SLACK_SHARE`, `BAND_SLACK_PX`),
  with a flag that says so (`caption_band_overlap_accepted`). A face that sits low in most samples still fails.
- **Why a setup fails.** preview_framing setups now carry `near_crop_edge`, `into_caption_band`,
  `caption_band_overlap_px` and `caption_band_overlap_accepted`, so Clips can name the real reason instead of "no face".
  face-audit.json's per-setup `into_caption_band` held the caption line's pixel row instead of the count: fixed.

# Release: 0.13.1 (framing knows one speaker place per camera angle and cuts the crop at the camera cut)

For humanitylabs-org/wizard-os#1336 (a bug fix, on for everyone). TSR footage is a two-camera cross-cut: James sits at
about x 598 on his camera, Novaire at about x 1400 on his, with the marble bust at the left of Novaire's camera. 0.12.10
took ONE known speaker place, so the place Clips knew from trickster #4 (James's, x 598) framed nobody on trickster #3,
which is mostly Novaire's camera, and the Short was refused ("he is not there in that stretch"). A kept segment that
crossed a camera cut also got one crop between the two people.

- **framing.speaker_x can be a list** of known places, one per camera angle (1-8 numbers, source px; one number works as
  before). Each sample frames the face at whichever known place has one (`face_audit.frame_at_places`): a live face
  first, then the one nearest its place, live or still (Novaire, calm behind his microphone, is taken for a picture by
  the motion check), within 8% of the width (`SPEAKER_PLACE_NEAR`; a seated speaker's face centre moves ~50 px at
  1080p, so a picture on the wall of the other camera is never "at" a place). A face at no known place (the bust, a
  picture on the wall) is set aside; a sample with nobody at any known place frames nobody. One place's crop is never
  used on the other angle.
- **face_spots.** Every preview_framing setup also says where the faces it framed sat (`face_spots`, like
  `still_spots`): a setup over a camera cut shows both people's places, so the caller can learn each angle's place
  from the footage itself.
- **Camera cuts.** With several places, where two samples of one kept segment frame different places, the cut between
  them is found to the frame (`face_audit.picture_cuts`: the one whole-picture change of at least 6 grey levels that is
  3x any other change in between; a person moving or camera noise is not a cut) and the segment is split there. Each
  part gets its own fixed crop (crop-ledger ranges per part, output times frame-exact from the edit map,
  `face_audit.output_time`). preview_framing setups of a split segment carry `source_spans`; the audit lists
  `speaker_places` and `camera_cuts`.
- Without speaker_x, or with one number, nothing changes (the still-face rule stays 0.12.7's).
- Measured on a TSR-like cross-cut made from a real interview (angle A: talking speaker at x 598, a picture of a face at
  x 1645; angle B: calm speaker behind a mic at x 1415, bust at x 289; cuts inside kept segments): 0.13.0 with x 598
  framed nobody on angle B (3 of 4 setups failed); 0.13.1 with [598, 1400] found all 4 cuts at the exact frame and
  framed every angle at its own place, every setup passing, the bust and the picture never framed.
- Tests: `test_speaker_places_frame_each_camera_angle_at_its_own_place`,
  `test_a_camera_cut_is_found_to_the_frame_and_movement_is_not_a_cut`.

# Release: 0.13.0 (a Short can end with "Full discussion ↓" pointing at its full clip)

For humanitylabs-org/wizard-os#1266 (a feature; Clips asks for it only while its switch `end-prompt` is on). A Short
that links its parent clip on YouTube shows a related-video pill under the player; James wants the Short's last seconds
to point at it. It was drawn once by hand with an ffmpeg overlay, because no render option or style slot could.

- **render_final options.end_prompt** (`true`, or `{"text": "<1-32 characters>"}`; default text "Full discussion"):
  one opaque dark pill with the text and a drawn down arrow, in the style's caption font, on the picture for the last
  2.5 s (`end_prompt.start_frame`: frame-exact, never the first frame). Hard on and hard off: no fade on picture or
  audio, so the last frame is as bright as the ones before it (the loop rule, wizard-os#1168).
- **Placement** (`end_prompt.place`): centred, at the lowest spot that keeps 24 px clear of the caption band
  (`safe_rect`), every text layer's ink box (titles, footer) and YouTube's bottom 22% (title, channel, related-video
  pill). House style: y 1091-1194 above the captions; a Window Noir-shaped pack: just above its caption band.
- **Every style.** Crop renders (house plain and motion, crop packs): `end_prompt.py stamp` draws it on the picture
  frames (losslessly) before James' encode.py burns the captions on top. Window packs: `style_render.py` draws it.
  `end-prompt.json` + `end-prompt.png` record what was drawn where.
- **Checks.** The picture checks (final_render.py, motion_frames.py, style_render.py) leave its box out, and
  `end_prompt.verify` decodes final.mp4: the pill must match on its first, middle and last frame (>= 90% of its pixels)
  and must not be on frame 0 or the frame before it starts (< 85%). The result shows it as `end_prompt` and the check
  `end_prompt_shown`; a failure fails the render's checks.
- Without the option nothing changes: no file, no check, no key in the result.
- Tests: `test_end_prompt_on_the_last_frames_in_window_and_house_renders`.

# Release: 0.12.10 (framing can name where the speaker sits: he is framed there, a bust never)

For humanitylabs-org/wizard-os#1275 (a bug fix, on for everyone). After 0.12.7 the trickster restyles #2 and #3 still
cropped James out: the face check called him "a face that never moves" in 85 of 88 samples. On the TSR set he sits in a
near-black studio behind a large microphone that hides his mouth, his head nearly still while he looks down and talks.

- **The still-face rule stays 0.12.7's.** Two tries at loosening it (a calm face counts as live) framed busts and frozen
  pictures as soon as camera noise or codec flicker was added (tester rounds 1 and 2). Measured on 249 faces in 160
  clips, burst-averaged and at lags from 1 frame to 8 s: the calmest speakers change less (0.5-0.6 grey levels a cell
  per 0.5 s) than a still bust under ordinary camera noise (0.7-0.9), so no motion threshold can separate them. A bust,
  statue or picture is ignored exactly as before; nothing changes for a call without `speaker_x`.
- **framing.speaker_x** (preview_framing, capture_motion, render_final): where the caller knows the speaker sits in the
  source (Clips: the crop of an earlier render of the same footage). Each sample frames the face nearest that place
  (within 12% of the width), even one the motion check took for a picture, and sets every other face aside, so a bust
  is never framed, even one whose noise made it look live; a sample with nobody at that place frames nobody and is
  reported in `no_face_samples`. The audit flags it, and each setup reports `framed_at_speaker_x` and `still_spots`
  (where the ignored still faces sat) so Clips can ask again at the place it knows.
- James chose this on 4 Dec (decision A on wizard-os#1275): a seated speaker is framed at his known place; footage with
  no known place is refused by Clips with a plain reason, never rendered without his face.
- Tests: `test_speaker_x_frames_the_speaker_never_the_bust`, `test_a_flickering_bust_on_a_black_studio_stays_still`.

# Release: 0.12.9 (a Short joined from many ranges punches in and out at every join)

For humanitylabs-org/wizard-os#1262 (a feature; Clips sends several joins only while its switch `multi-cut-shorts` is on).
Clips can now render one Short from a saved section with several word cuts (a "debate preview": a hook, the other host's
reaction, a few quick back-and-forths). DeFleur took at most 4 joins and kept the window picture punched in from the first
join to the end, so the second and later joins showed no cut.

- **Up to 15 joins.** `start_edit(joins=...)` (`styles.check_joins`) takes up to 15 increasing source seconds (16 ranges).
- **Punch in and out.** The window renderer (`style_render.punched_at`) punches in after every odd join and back out after
  every even one, and its live check's reference does the same. One join renders exactly as before (plain, then punched in
  to the end); the reference test render is unchanged.
- Test: `test_multi_cut_joins_punch_in_and_out_at_every_join` (15 joins accepted, 16 refused; a 4 s window render with joins
  at 1, 2 and 3 s punches exactly the 48 frames of 1-2 s and 3-4 s and passes the live check).

# Release: 0.12.7 (a speaker who talks with a still head is a live face, not a statue)

For humanitylabs-org/wizard-os#1268 (a bug fix, on for everyone). Restyling trickster Shorts #2 and #3 failed: the face
check called James's own face "a face that never moves (a bust, statue or picture)" in 88 of 90 samples while he looked
down and talked. The still-face rule (wizard-os#1128) looked only at the MEAN change of the whole face box, which a
talking mouth in a still head barely moves.

- **Part of a face moving counts.** `face_audit.still_faces` also splits each face into a 4x4 grid; when its most-changed
  cell changes by at least 1.5 grey levels and by more than 3x the frame's own noise (the median cell change over the
  whole frame), the face moved. A bust, statue or picture still changes only as much as the codec noise and stays ignored.
- Measured with this image's own face audit on real interview footage (1280x720, head held still, only the lips moving):
  0.12.6 "no live face found ... a face that never moves ... 79 of 79 samples", setup failed; 0.12.7 setup passes, the
  face live in 73 of 79 samples (the 6 others are a pause in speech). A frozen frame is still called still in 79 of 79.
- Tests: `test_a_still_head_that_talks_is_a_person` (fails on 0.12.6), `test_a_face_that_never_moves_is_not_a_person`.

# Release: 0.12.6 (a hard cut can be joined with a short crossfade; preview_framing says where no face was found)

For humanitylabs-org/wizard-os#1244 (a bug fix, on for everyone). Trickster Short #4 kept the tag "right?" and the false
start "Because it that" four rounds running: every boundary Clips tried either clipped a kept word or left part of the
word heard, so Clips put the word back. James: when a cut can't be made cleanly, fall back to a hard cut with a short
crossfade rather than keeping the word. And 36.55-38.70 s showed only hands or half a face, yet the setup passed.

- **Crossfaded hard cuts.** `apply_cuts` takes `crossfade_ms` (0-80) on a cut. That splice is joined with an equal-power
  crossfade (the source plays on past the kept span's end under the source before the next kept span) instead of the 5 ms
  de-click; the edit keeps its exact length, so the time map, captions and picture stay in sync. `pcm-assemble` takes the
  optional `crossfades` list; `declick.json` and the report (`crossfaded_splices`) list each one. Merged cuts keep it.
- **Hard-cut edges placed by listening.** Aligned word times run up to ~0.2 s off where words run together, so a hard
  cut on them ate the kept "Because" or left part of "right?" fused into it ("victim, Raikkon we're"). Before assembly,
  a new `edge-search` stage tunes each crossfaded hard cut (nearby ones together, every cut applied): it transcribes a
  ~2 s window around the splices with each edge on the asked place and on the quietest valleys up to 0.25 s away, and
  keeps the edges whose window keeps the neighbouring words and drops the removed ones. The report lists
  `listened_edges` (asked, chosen, what was heard).
- **A kept word the short window doesn't hear fails the gate.** The short-window re-check around each word-level cut
  now also looks for the kept words right next to it (`splice_checks[].kept_not_heard`); one not heard is a kept word
  lost near the cut (the whole-edit pass had filled the eaten "Because" in from context and passed).
- **Where no face was found.** `preview_framing` setups carry `no_face_samples` ([kept segment, source seconds]) and
  `sample_step_s`. A setup still passes on its other samples, as before; Clips covers those stretches with a picture.
- Tests: `test_a_hard_cut_asked_with_crossfade_ms_is_crossfaded_not_declicked`,
  `test_clean_cuts_keeps_crossfade_ms_and_refuses_a_long_one`, `test_hard_cut_edges_are_chosen_by_listening`,
  `test_a_kept_word_the_short_window_does_not_hear_fails_the_cut`. Box-like runs on this image (real Transcriber,
  Speaches faster-whisper-small) on a run-together "...the victim, right? Because it that we're seeing...": hard cuts on
  the aligned word times went from "victim, Raikkon we're seeing" (0.12.5 placement) to "as the victim, because we're
  seeing the world" (tag start moved 6.62 -> 6.45 s by listening); Clips' own tightening on it ended "as the victim,
  because we're seeing the world" in every 2 s window. Interview footage with the face covered for 2.1 s: the setup
  passed with `no_face_samples` at 5.53-7.57 s.

# Release: 0.12.5 (caption spellings and recogniser names are on for everyone; the switch is gone)

For humanitylabs-org/wizard-os#1021 (switch-default: the feature was approved at show-and-tell, so it is always on).

- **Switch removed.** `caption-spellings` ("Caption spellings for names") is no longer in `GET /api/switches`; the app's
  switch list is empty. `start_edit(vocabulary=[...])`, `apply_cuts`/`render_final` `caption_spellings` and the
  `final-render`/`asr` stage inputs are always accepted (still validated). Without them nothing changes.
- **Saved value cleared.** On start the service drops a saved `caption-spellings` value from `switches.json`; the MCP
  server no longer reads that file (`WIZARD_SWITCHES_FILE` is gone).
- Tests: `test_caption_spellings_render_and_the_gate_still_counts_spoken_words`,
  `test_removed_caption_spellings_switch_is_forgotten`, `test_mcp_caption_spellings_and_vocabulary_are_always_on`.

# Release: 0.12.4 (a motion composition can be fullscreen inserts alone, with no drawn beat)

For humanitylabs-org/wizard-os#1234 (a bug fix, on for everyone). James on trickster #4 draft-8: the "animation overlay that's
just some rectangle bars with words in it that flips ... adds absolutely nothing ... It's not a diagram". Clips' TSR imagery
style had to put one animation in every Short because `submit_motion` refused a plan without beats ("plan.beats must list
1..200 beats"), even when the Short's visuals are all generated images shown as fullscreen inserts.

- **Inserts alone are a valid plan.** `motion.validate_plan` takes `beats: []` when `plan.inserts` lists at least one insert;
  a plan with neither is still refused. Smoke/proof capture, the final motion render and its checks (`inserts_show_media`,
  no motion outside the planned windows, captions) run unchanged; the proof samples the start, 0.25 s and the end, as for
  any plan, and the final check samples every insert window.
- `submit_motion`'s description says so, so an agent never adds a word card just to fill the plan.
- Tests: the motion submission test posts an inserts-only plan (201) and an empty one (422). A box-like run on this image
  (fake Transcriber, the pinned headless-shell Browser) rendered a Clips TSR composition with one baked image insert and no
  beat to a 1080x1920 final with `inserts_show_media` passing.

# Release: 0.12.3 (updates no longer fail: the app keeps no hard-linked files in its data)

For humanitylabs-org/defleur-video#26 (a bug fix, on for everyone). Updating DeFleur Video failed on any box that had
rendered clips ("Runtipi did not update defleur-video: Failed to copy app data for backup; the installed version was
kept"): each stage that reuses an earlier stage's file hard-linked it into its own `.stage` folder (`workflow.Ctx.ref`),
and the motion composition copy did the same (`motion.materialize`). Runtipi's pre-update backup refuses any file with more
than one name. A box-like run of the Piece 1 stages plus a style render left 108 such files (source.wav with 9 names).

- **Copies, not links.** `editing.copy_plain` makes a separate file: a reflink (copy-on-write, no extra space) where the
  filesystem supports it, else a byte copy. Both places use it; the same run now leaves none.
- **Old links are broken on start-up.** Before the worker starts, the service walks its data folder (never following
  symlinks) and gives every file with more than one name its own copy in place (same bytes, mode and times; skipped if
  the disk would fall under `VIDEO_DISK_RESERVE_MB`). Leftovers of an interrupted copy are removed. So the update after this
  one goes through on boxes whose data already has links.
- Tests: the Piece 1 render test asserts no data file has more than one name; a start-up test seeds linked files and checks
  they come out separate and identical, with symlinks left alone.

# Release: 0.12.2 (Shorts loop: no fade to black and no audio fade at either end)

For humanitylabs-org/wizard-os#1168 (a bug fix, on for everyone). James: "shorts repeat automatically. So that's really not
good to have a fade out." Window Noir Shorts ended by blending the picture to black over 0.4 s and fading the audio out over
the same stretch (on the Inflation Short it clipped the tail of the last word), and started from black over 0.3 s, so every
replay dipped through black and silence: `style_render.py` applied a pack's `finish.fade_in_s`/`fade_out_s` to the whole
picture and the audio.

- **No edge fades.** The window renderer never fades the whole picture or the audio at the start or end of a Short. A pack's
  `finish` fades are still accepted (installed packs such as Window Noir v1 carry them, so nothing has to be re-published)
  but not applied; the audio gets only a 5 ms de-click ramp at each end. `layout-ledger.json` `finish.applied` records it
  (`picture_fade_s` [0, 0], `audio_declick_s`, `pack_fades_ignored_s`), and the render check samples the edge frames like any
  other. Loudness, the limiter and the sample-exact length are unchanged. Fades on inserted images stay. The house path
  (James' `encode.py`, also TSR imagery) never had edge fades and is unchanged.
- **The agent is told.** A chosen style's guide (`start_edit`, `workflow_guide`) carries `style.loop_edges`: no fade at
  either end whatever the style's STYLE.md says, don't add one another way. Clips' style handoff says the same.
- Re-rendering an existing styled project (render_final again, e.g. a draft's own render script) now gives the same Short
  with no fades at either end.
- Tests: `assert_loops_without_fades` (the issue's measure: last 0.5 s frame mean within 10% of the 2 s before, first and
  last frames not dark, every 0.1 s of the final 0.5 s of audio at the level before it) on the style reference render (pack
  asks for 0.3/0.4 s fades), the window final-render stage and the house final; they fail on 0.12.1 (last frame at 0.10 of
  the frames before, audio 7517 -> 910 RMS over the last 0.5 s) and pass here.

# Release: 0.12.1 (tags with no quiet point are cut; a removed tag is listened for at its splice; a held ending fits the timeline)

For humanitylabs-org/wizard-os#1175 (a bug fix, on for everyone). Trickster #4's fourth run kept both tag "right?"s
although Clips counted one as cut: the aligner had squeezed the 0.35 s word to 0.16 s, the cut over that span left most of
it, and the whole-edit re-transcription ran it into its neighbours, so nothing reported it. The other tag's cut, taken
together with the "And" after it, was refused because that "And" (aligned late, past the cut placed on the waveform)
counted as a kept word the edit had lost.

- **Short-window re-check.** After every apply_cuts, each cut that removes 1-4 words (a tag, a filler, a lead-in, Clips'
  plain looser cuts too) is listened to again: the edited audio 1 s either side of its splice goes through the
  Transcriber on its own (windows merged, at most 8 per run). A removed word heard there more often than the kept words
  placed in that window explain is reported in `removed_words_still_heard` (`basis: short-window re-check ...`), now also
  for segment-only calls; every window is in `splice_checks` (window, ASR job, text, what was still heard).
- **No quiet point: a hard cut, not a kept word.** A `remove_words` word run into its neighbours with no quiet point
  was skipped (`word_cuts_skipped`, the word stayed). The caller asked for it to go, so it is now cut hard over where
  its sound can be: its aligned span widened by up to 0.25 s (an aligner can squeeze a 0.35 s "right?" to 0.16 s), never
  into the neighbours' aligned spans, the splice de-clicked like every splice. The row says `no_quiet_point`. A
  neighbour it clipped shows in the dialogue gate; a leftover in the re-check.
- **A plan held to the reported end fits.** apply_cuts reports the edit's length rounded to 1 ms (44.039 s for
  44.038667 s); a beat or insert ending up to 1 ms past the real end is moved onto it instead of failing the capture.
- **Asked-for words are removed.** A word named in `remove_words` counts as removed (never as a kept word lost near a
  cut), wherever its alignment sits against the cut DeFleur placed on the waveform. Whether it is really gone is the
  re-check's job.
- Tests: `test_a_removed_tag_is_listened_for_on_a_short_window_at_its_splice`,
  `test_an_insert_held_to_the_reported_end_is_inside_the_timeline`, `test_an_early_aligned_removal_never_cuts_into_the_neighbours_vowel`.

# Release: 0.12.0 (a bust or statue is never the face a Short frames; captions can follow the caller's transcript)

For humanitylabs-org/wizard-os#1128 (a bug fix, on for everyone). James's trickster #4 Short ended on 2.7 s of a marble
bust: the face audit took every YuNet detection as a person (19 of 19 samples "detected" the statue), so the crop
framed it and the audit passed. Its captions read "IS IT COHERENT? WHAT'S THE WORLD" for the spoken "coherent with the
world": the burned captions came only from the box recogniser's re-transcription of the edited audio.

- **Live faces only.** `face_audit.py` keeps a small grey copy of every sampled frame and drops a face that sits in the
  same place (box overlap >= 0.6) in at least 3 samples within 8 s with a median change under 2 grey levels between
  consecutive sightings (same face region compared in both frames, so detector jitter is not movement; a centre or size
  change of 10% of the face width is a move). On real interview footage a person's median change is 7-25 and a still bust
  on the same footage 0. Ignored faces are drawn grey on the evidence image and counted per setup
  (`still_faces_ignored`); the audit says `live_faces_only: true` (also in preview_framing). A kept segment with no live
  face at all is its own setup and fails ("no live face found"), instead of riding on its neighbour's crop, so the
  caller can frame another person or cover it with a visual. The render's crop uses the same audit.
- **Caption words.** `render_final(options.caption_words=[{word, start_s, end_s}])` (source seconds of the project's
  file, optional, no switch): the kept reference words are mapped through the edit map; where the edited-audio
  transcript disagrees with them on a short run (<= 6 words each side, within 0.6 s), the captions show the reference
  words inside the heard run's time span, and matching words take the reference's punctuation. Timing always stays the
  edited audio's; caption spellings still apply after it; the delivery gate is unchanged. Receipt `caption-reference.json`,
  result `captions.reference.replaced`.
- Tests: `LiveFacesAndCaptionWordsTests` (a still bust is ignored and a talking face never is; seen twice is not enough;
  a misheard run is replaced, cut words never come back, far or long disagreements stay as heard).

# Release: 0.11.0 (Shorts play like scripted dialogue: tighter pauses, word removals, de-clicked splices)

For humanitylabs-org/wizard-os#1078 (a bug fix, on for everyone). A Short kept its lead-ins, tag "right?"s, filler "like"s,
false starts and most of its pauses: start_edit's proposal is rule-only, pauses under 0.5 s were never touched and a cut
pause still kept 0.3 s or more, and every splice was a hard sample cut.

- **Pauses.** Every measured-silent gap over 0.35 s (was 0.5 s) is proposed, cut down to a ~0.2 s beat: 0.1 s past each
  audible word edge (`EDGE_GUARD_S` 0.15 -> 0.1; `TAIL_MARGIN_S` 0.1 unchanged), so word tails and onsets stay.
- **Word removals.** `apply_cuts(project_id, segments, remove_words=[{first, last, reason}])` removes words by start_edit's
  word index (at most 12 per entry, 200 entries). The app places each cut against the waveform exactly like its own
  filler cuts (`editing.word_span_cut`: inside the neighbours, extended into the measured-quiet part of the gaps), so a
  removed filler "like" or false start never clips a neighbour and the pause around it closes to the same beat. Word
  alignment is only an estimate in connected speech (a removed "like" kept its "-ke"; a tag "right?" aligned 0.15 s late
  kept "ri-"; a false start aligned early put its cut inside the vowel of "think"), so each edge follows the word's
  unbroken sound to its real onset/offset, then moves to the nearest gap frame (30 dB under speech on the 300-8000 Hz
  band, so a neighbour's sibilant "s" counts as sound) within 80 ms, or between touching words to the nearest frame at
  least 10 dB under speech within 60 ms, never past a neighbour's middle. A removal with no such point on either side is
  not cut (`word_cuts_skipped`, "the word stays rather than clip a sound"). The report lists every cut edge that sits in
  a sound (`cut_edges_in_sound`), hand-written ones included. The answer lists them as `word_cuts`; the apply_cuts report adds
  `removed_words_still_heard` (a removed word the re-transcribed edit still hears at its splice: a leftover fragment).
- **Sound check.** A cut's speech-like sound outside aligned words is allowed up to the aligned length of the words the
  cut removes (a misaligned first word's own sound is not untranscribed speech); everything else is as before. This is how Clips' tightening pass (Company Claude Opus) and the agent remove what
  rules can't find; the app still never calls a model.
- **De-click.** pcm-assemble fades the last and first 5 ms around every splice between two non-adjacent source spans
  (`workflow.declick`, receipt `declick.json`); sample count and every other sample stay exactly as assembled.
- **Guide and skill.** The house rules name the 0.35 s rule and `remove_words`, and say a project whose dialogue the app
  that started it already locked (a finished apply_cuts run from Clips) keeps that cut: the agent reports it and asks only
  about the motion plan.
- Tests: `test_pause_over_035_s_is_shortened_to_a_beat_of_about_02_s`, `test_word_removals_are_placed_inside_neighbours_and_close_the_pause`,
  `test_assembled_splices_get_a_short_declick_ramp`, `test_a_late_aligned_word_is_cut_from_its_real_onset_and_a_leftover_is_reported`,
  `test_an_early_aligned_removal_never_cuts_into_the_neighbours_vowel`.

# Release: 0.10.1 (a render worker with no free slot never stalls a Short)

For wizard-os#1025. In 0.8.0 to 0.10.0 a runner that kept asking for work with `free_slots: 0` (the Mac below its disk reserve,
short on memory, or refusing setup) still counted as live, so this box's worker skipped every waiting motion-capture
and final-render stage and a Short could wait forever.

- **Only a runner with room holds a stage.** The registry keeps each runner's `free_slots`. A waiting render stage
  waits for a runner only while a live runner reports a free slot, and at most 30 s (`HOLD_S`) from when that runner
  had room; otherwise this box renders it, one at a time, as without a runner.
- **Queue room** counts only the slots a runner can use (its free slots plus the stages it is running), so a full or
  low-disk runner no longer lets more stages queue than this box can render.
- A runner whose every slot is busy with this box's stages still holds the next one (a slot frees up when one
  finishes), also at most 30 s; a finished result frees its slot at once, so a Short's next stage is not lost to a
  stale `free_slots: 0` between claims.
- **Each stage says why it fell back.** The claim takes an optional `note` (one short line, why the runner has no
  room, e.g. "The Mac is low on disk"). While a runner is involved, the job JSON carries `render_place` (`where`,
  `why`, and a plain `status` such as "The Mac is low on disk: rendering on this box, one at a time"), the same
  `status`/`why` appear per stage in `GET /v1/remote/status` (which also lists each runner's `free` slots and `note`,
  and `given_back` for a stage a runner handed back), and `get_status` / `render_final` show it as `render_status`.
  Without a runner nothing is added.
- Tests: `test_runner_with_zero_free_slots_never_blocks_this_box` (fails on 0.10.0: the stage stays queued) and
  `test_a_stage_that_falls_back_says_why`.
# Release: 0.10.0 (editing styles: style packs, the window layout, a style per project)

For humanitylabs-org/wizard-os#1012 (Clips Pipeline: choose a Shorts style, make both, split-test them).

- **Style packs (`styles.py`).** A pack is data in `<style-id>/<version>/`: `style.json` (schema `defleur-video-style/1`: id, name,
  author, version, preset overlay, layout, text layers and slots, insert box and pacing, joined-range punch-in, output finish, agent
  rule overrides, 1-3 references), `STYLE.md` (the agent's editing guide for the style) and optional `references/`. Validation refuses
  unknown keys, fonts not installed here, anything that isn't data (scripts, other files) and anything the renderer can't draw yet
  (Ken Burns, transitions, other caption animations, caption-free stretches, moving-video inserts in a window), each with one plain
  reason. Installed under `/data/styles`; a version is offered only after its reference test render passes; retiring hides it and
  never touches past edits. `defleur-house` is built in: today's preset (same hash) and today's rules.
- **MCP.** `capabilities.styles` and `workflow_guide(style=...)` list styles and give a style's STYLE.md plus the rules it replaces;
  `start_edit(..., style, style_version, joins)` records the style on the project; `submit_motion` checks a window style's insert
  pacing; `render_final({'slots': {...}})` takes the approved title/tagline. New maintainer tools: `list_styles`, `install_style`,
  `test_style` (the fixed reference test render), `retire_style`.
- **Window layout (`style_render.py`, app-original).** 16:9 footage contain-fitted into the pack's window on a background canvas with
  an optional light grade, a punch-in after a joined range, still-image inserts contain-fitted into the pack's image box with fades,
  persistent text layers (fixed text and per-Short slots), karaoke captions (active-word colour, first-word pop, top-anchored band),
  the whole-picture fade (none since 0.12.2: Shorts loop) and the audio finish (fades, gain to the loudness target with a 4x-oversampled limiter under the true-peak
  ceiling, sample-exact length). James' `encode.py --verify-only`, the decode/framemd5/source-region checks and the delivery gate run
  unchanged on it; `live-check.json` holds decoded-pixel window/layer/caption/insert checks and the measured loudness.
- **Fonts.** Playfair Display Italic and Cormorant Garamond (+ Italic), SIL OFL, from google/fonts at a pinned commit with hashes.
- **Nothing changes without a style.** House renders are byte-identical (same final SHA-256 on the same input with and without this
  release), `start_edit`'s house result keeps exactly its keys, and the house rules text is unchanged.
- Tests: `test_style_pack_validation_refuses_with_plain_reasons`, `test_style_registry_house_default_test_gate_and_retire`,
  `test_style_rules_replace_house_text_only_when_a_style_is_chosen`, `test_style_pacing_and_slots_refused_with_reasons`,
  `test_style_reference_test_render_window_layers_inserts_captions_finish`, `test_window_style_final_render_stage_and_house_untouched`.

# Release: 0.9.0 (caption spellings for names, behind the switch caption-spellings)

For wizard-os#1021 (misheard names in Short captions: "Pukwudgies" burned as PUG / WUDGIES, "Novaire" as NOVER).

- **App switch `caption-spellings`** ("Caption spellings for names", off by default, `GET/POST /api/switches`). Off: the
  new arguments below are refused with a plain reason and every request, report and render is as in 0.8.0.
- **`caption_spellings`** in `apply_cuts` (kept for the render) or in `render_final` options (replaces apply_cuts' list):
  `{"pug wudgies": "Pukwudgies", "novair|nover": "Novaire"}`. A pattern is one or more words, `|` gives alternatives;
  matching uses the joined, case- and punctuation-free words, so it also catches `Pugwudgies` and words that fell into two
  caption chunks. The matched words become the right word(s) over the same time span (trailing punctuation kept) before
  James' caption_layer.py chunks them (`final-render` stage input `caption_spellings`, also on a render worker). The
  report's `captions.spellings` lists each change and any pattern never heard; `caption-spellings.json` is the receipt.
- **The delivery gate is unchanged**: it still compares the edited-audio transcript (raw recogniser words) with the final
  audio's transcript, so a lost spoken word still fails it. Only the burned caption words change.
- **`start_edit(vocabulary=[...])`**: names the recogniser should expect (the show's list plus the project's). They go to
  the Transcriber as the whisper prompt (`Names and terms: ...`) for every transcription of that project: source, edited,
  near-cut re-checks and the final audio, so the gate compares like with like (`asr` stage input `vocabulary`).
- Tests: `test_caption_spellings_join_words_split_across_caption_chunks`,
  `test_caption_spellings_render_behind_the_switch_and_the_gate_still_counts_spoken_words`,
  `test_mcp_caption_spellings_and_vocabulary_follow_the_switch`.

# Release: 0.8.0 (arm64 image; capture and final render can run on a render worker)

For wizard-os#997 (Company Clips Shorts render on the Mac render worker, several at once).

- **arm64 image.** The image is now published for amd64 and arm64 under the same tag. Each architecture is built and
  tested natively on its own GitHub runner (`ubuntu-24.04` and `ubuntu-24.04-arm`), never under emulation; the
  hash-locked `requirements.lock` already pins aarch64 wheels for every package (checked with
  `uv pip install --python-platform aarch64-unknown-linux-gnu --require-hashes`). Runtipi lists `amd64, arm64`.
- **Remote render stages (`remote_stages.py`, `stage_runner.py`).** An outside runner may take a waiting
  `motion-capture` or `final-render` stage: `POST /v1/remote/claim` (same app version only), `GET
  /v1/remote/jobs/<id>/bundle` (source, motion composition and the referenced stage folders as one tar), run
  `python3 /app/stage_runner.py /work` in this same image, then `POST .../result` (a tar of `result.json` + the flat
  stage folder). DeFleur checks every file's SHA-256 and size against `result.json`, the stage, the app version and
  the source and plan hashes before the job becomes `needs_review`; the result sits in the same project and job as a
  local render (plus `render_host`). `POST .../heartbeat` carries progress; `POST .../give-back`, a runner that stops
  reporting for 5 minutes, or a runner that stops asking for work (20 s) puts the stage back on this box's own
  worker. `GET /v1/remote/status` says where each active render stage is.
- **Nothing changes without a runner.** With no runner asking for work, the worker, the two-job queue and every
  result are exactly as in 0.7.2. While a runner is live, the queue gets room for its slots (parallel Shorts), and
  `get_status` / `render_final` / `capture_motion` name the `render_host`.
- **House-look check per architecture.** CI renders the same motion Short (`scripts/test-render-smoke.py`: proof capture
  through the Browser app's pinned headless Chromium, then final render) on amd64 and on arm64 and fails unless the
  two finals have the same size and length and decode to the same picture (average PSNR >= 40 dB).
- Tests: `test_remote_stage_round_trip_matches_a_local_render` (same artifact hashes as a local render),
  `test_remote_stage_given_back_tampered_or_silent_renders_here`, `test_remote_queue_room_only_while_a_runner_is_live`.

# Release: 0.7.1 (name and version without the Testing label; no code change)

The whole of Wizard OS is pre-release, so the store name drops "(Testing)" and the version drops `-testing`. Same code as 0.7.0-testing.

# Release: 0.7.0-testing (captions always on; James' house style by default; image built in this repo)

## Captions stay on for the whole video (house preset)

From James' review of a motion split test (2026-10-10): the author suppressed captions on every motion beat, about 19 of 27 s,
because the guide allowed "caption integrated or suppressed". House rule: captions run for the whole video.

- `defaults/james-preset.json` sets `caption.always_on: true`. `submit_motion` (and every later capture/render that rebuilds the
  ledger) refuses a plan with any `caption_suppress` range or a beat with `caption_treatment: 'suppress'`, naming each range.
- SKILL.md, `motion_contract` and the `submit_motion` description now say captions stay on and graphics stay out of the caption
  band (y 1220-1460). Owner/project presets that set `always_on: false` keep the old behaviour.
- Test: `test_house_preset_keeps_captions_on_for_the_whole_video`. Container suite: 63 tests OK (1 skipped), audio gate rc 0.
- Real-file check: the split-test house plan (captions off 3.45-11.45, 14.5-22.45, 23.55-26.6 s) is now refused; re-rendered with
  captions on, the delivery gate passes, 0 words lost, and captions show on 607/659 frames - every caption-free frame is a pause
  between words.

## James' house style by default (captions, tight cuts, full-frame visuals)

From Miguel's test on 0.6.5 (Hermes + Opus 5.5, 2-minute talking head): the edit kept a 3.1 s "um ... [dead air]" gap and ~12 s of
pauses, the captions were mixed-case DejaVu with no visible active-word highlight, and one split-screen layout with the speaker in
a corner tile held most of the video. Cause: the package shipped the deliberately neutral preset and conservative cut rules, not
James' working pipeline.

- **Captions:** `defaults/james-preset.json` is now the module default (neutral stays available as a project/owner preset). ALL CAPS
  heavy sans (Montserrat Black; Arial Black via a licensed project font_path), 2-4 words per chunk broken at sentence ends, pauses and
  long words, white words with the spoken word green (slightly larger, only while spoken), one yellow key term per chunk from
  `plan.caption_emphasis`, black stroke + shadow, auto-fit inside the safe box. Image adds `fonts-montserrat`.
- **Tight cuts by default:** stutters (first of a repeated word, except grammatical doubles like "that that") and comma-isolated
  padding ("you know", "I mean", "like", "right", ...) are proposed with fillers and pauses; the guide tells the agent to present the
  tight edit as the default and to propose a hook trim for warm-up openings.
- **Noisy-room pauses:** `energy.py` adds Hann-windowed 300-3400 Hz voice-band and 300-8000 Hz tail-band envelopes. Silence screening
  uses the voice band with a noise-floor-aware threshold, and word-tail protection uses the tail band, so low-frequency room rumble
  no longer blocks a pause cut, while an untranscribed voiced "uh" still goes to owner review. On Miguel's output: 1 -> 17 proposed
  cuts (10.6 s), the 0:33 3.1 s gap is now cut, the 1:37 gap (a real untranscribed "uh") stays as a review item.
- **Visuals:** SKILL.md and `motion_contract` now require full-frame beats with full-bleed backgrounds, returns to the speaker
  full-frame, no corner-tile/split-screen dashboard, phone-size type minimums, and one reading locus (caption integrated or suppressed).
- Tests: rumble-vs-hidden-uh screen, stutter/padding vs grammatical doubles, caption colours (green active, yellow key term, nothing
  green between words). Same 3 environment-dependent failures as main when run outside the container (GSAP/stable_whisper absent,
  Pillow present in the service Python); all others pass.

# Release: 0.6.5-testing (motion graphics by default, live render progress, agent check, SKILL.md)

From the owner's one-sentence test on 0.6.4: Hermes (with GPT) delivered a clean edit with NO motion graphics, because the guide
called them optional ("skip this for a plain captioned talking-head video"). get_status also looked frozen for about 15 minutes during render_final.

- **Motion graphics by default.** GUIDE (`default_edit` and steps 0-10), the MCP `instructions`, and the start_edit, apply_cuts,
  submit_motion and render_final descriptions now define a DeFleur edit as: approved cuts + motion graphics + captions + crop.
  Right after start_edit, the agent drafts a motion plan (beats with source times, the spoken words each explains, and what changes) and
  shows it with the cut list in ONE approval question. apply_cuts returns `time_map` (source to edited seconds), because
  submit_motion's plan is in edited seconds, so the order is: approve, then apply_cuts, then author and submit, then smoke, then proof, then `render_final({'motion': true})`.
  The agent renders plain only when the owner asks, the Browser app is missing, or capture keeps failing. `render_final({})` then returns a
  `plain_note` (optional `plain_reason`) telling the agent to explain why. The report lists `beats_delivered` and `inserts_delivered`.
  Tests: `test_guide_defaults_to_motion_with_one_combined_approval`.
- **Live progress.** Cause: get_status computed `elapsed_s` from the run file's last save, and the file was only saved between app
  stages, so a 15-minute final-render froze at 48.9 s. Now `elapsed_s` is computed when status is read. Each workflow stage writes a
  `<job>.progress` sub-stage file (prepare, face-audit-crop, motion-capture with a live frame count, live-frames-crop,
  captions-encode, motion-pixel-check, encode-verify, live-pixel-check, decode-check). The job API returns it and the MCP run
  mirrors it, so get_status shows `step`, `step_elapsed_s`, `sub_stage`, `stages_left` and a rough `estimate_remaining_s`.
  Tests: `test_render_status_elapsed_is_live_with_sub_stage` and `test_job_progress_file_is_live_and_cleared`.
- **Agent check (step 0).** `workflow_guide(agent_harness, agent_model)` returns `agent_check` {intended, detected_client, claimed,
  match: true|false|"unknown", warning, requires_owner_confirmation}. The intended setup (Hermes Agent with Claude Opus 5.5,
  `claude-opus-5-5`) lives in one constant, `INTENDED`, and accepts `[1m]`, provider-prefixed and dated ids. The app's /mcp proxy remembers
  each peer's MCP initialize `clientInfo`. The server is stateless, so tool calls never see initialize themselves. Hermes Agent
  sends the Python SDK default `mcp/0.1.0`, which is reported as "consistent with Hermes, not proof". Known other clients
  (claude-code, cursor, ...) make the result a mismatch. The model is only what the agent reports, and a missing model counts as unknown.
  Tests: `test_agent_check_match_mismatch_unknown` and `test_proxy_remembers_mcp_client_info`.
- **SKILL.md** (Agent Skills format, `name: defleur-video-editing`): the agent check, the combined approval, how to read the gates
  (`words_lost_near_cuts` versus `asr_variance_far_from_cuts`), framing flags (look at several frames), and what to report. It is served at
  `GET /SKILL.md` (no token, like /healthz; `X-Content-SHA256`) and as the MCP resource `defleur-video://SKILL.md`. GUIDE and the MCP
  instructions point to it, and it defers to workflow_guide if they ever differ. Test: `test_skill_md_served_and_agent_skills_format`.
- **Motion delivery gate bug (found only by the real-file run).** A motion plan with NO `caption_suppress` failed
  `captions_suppressed_where_declared` because the check required at least one sampled suppressed frame. That also failed
  `motion_check_pass` and `picture_map_verified`, so every motion edit without suppression failed delivery. The e2e fixture always
  declared a suppression, which hid it. Now no declared range means nothing to check; a declared range must be sampled and caption-free.
  Test: `test_motion_check_passes_plans_without_caption_suppression`.
- **Framing flag, now specific.** On the owner's file (portrait 4K, so the crop is the full frame), 201 of 244 sampled face
  boxes plus the 15% margin reach the caption top (y 1240), and only 9 touch the side margin. The flag now gives counts and how far
  (median and max px below the caption top: the chin and neck area sit under the captions) and says when no fixed crop can avoid it,
  instead of the vague "faces near safety margin or caption band". The check itself is correct: the face box bottom sits
  around 65% of the height, and that is where captions go. Test: `test_framing_flag_says_how_far_into_the_caption_band`.
- **Real-file motion run (the owner's exact 812 MB 4K60 HLG iPhone file, 121.7 s of speech; real Transcriber, Files, Browser, 0.6.5 image).**
  The agent check returned `false` for (Hermes Agent, gpt-5), `true` for (Hermes Agent, claude-opus-5-5) and `unknown` with no model; detected clientInfo
  was `mcp/0.1.0`. The default flow then ran: import 571 s, start_edit 114 s, 2 'um' cuts, apply_cuts 64 s (dialogue gate pass, 0.95 s removed),
  a 6-beat plan (an advice ladder that climbs level by level, a player-vs-coach comparison, and "many times over" dots), smoke 129 s, proof 83 s (12 reverse-seek frames byte-identical),
  render_final({'motion': true}) 2388 s (capture 1750 s for 7247 frames at 60 fps, captions and x264 361 s, checks ~190 s). Delivery gate passed,
  all 6 beats showed motion, nothing appeared outside the beats, and the result was 1080x1920 60 fps 120.78 s with 90 captions. Container memory.peak was 2.65 GB. get_status advanced
  every 20 s (frames_captured 76 -> 7247; the remaining time tracked the measured rate). The first run of the same flow exposed the
  caption-suppression gate bug above.

# Release: 0.6.4-testing (first real edit: false lost words, padded filler cuts, preview 422, no way back to uncut)

Found by the owner's first real edit (121.7 s iPhone 4K60 HEVC HLG, natural speech). Each fix has a failing-first unit test.

- **Dialogue gate: ASR variance is no longer "lost words".** apply_cuts compares the source-aligned kept words with a second
  Transcriber pass over the edited WAV. On real speech the second pass segments differently (the source had 16 words
  aligned to one instant, 22.98-22.98 s), so words far from any cut were reported lost. The editor now keeps each kept
  word's source timing (`cut_regions(..., timed=True)`) and locates every lost token (`editing.edit_word_review`):
  - lost within **0.5 s of a cut edge**, crossing a cut, or with unusable timing -> `words_lost_near_cuts`, **fails** the gate;
  - lost but wholly inside one assembled block and >= 0.5 s from every cut edge -> `asr_variance_far_from_cuts` (with
    timings), **does not fail**. Principle: assemble_pcm copies sample ranges, so such a word is byte-identical audio in
    the edit; the edit cannot have removed it. Collapsed (zero-length) alignments are located by their nearest timed
    neighbours (the bounded span must be inside one block and 0.5 s from cuts) and are now kept in the expected list.
  - Every word is still reported (`words_lost_vs_source`, `words_added_vs_source`). James' audio_gate.py is unchanged.
- **Delivery gate (render_final): edited audio vs final video.** The final audio is the edited WAV re-encoded and its
  custody is proven separately (source-region correlation >= 0.90, James' gate). Scattered lost words are ASR variance
  (`asr_variance`, located in edited time). The words check fails only when more than **max(3, 5% of words)** are lost or
  **3 lost words fall within 2 s** (a dropout looks like a cluster; ASR variance does not). `editing.delivery_word_review`.
  Older gate summaries without the new fields keep the strict rule.
- **Filler/repeat cuts never eat neighbours.** The +-0.02 s padding is clamped to [previous word end + 0.01, next word
  start - 0.01]; with adjacent words the cut trims the filler's own edge instead (owner's 'means' 38.12-38.38 | 'um'
  38.38-39.18 | 'right' 39.18 -> cut 38.39-39.17, was 38.36-39.20). Fillers separated by a real word are not merged.
- **Preview 422 "out-of-source span".** start_edit's duration is the audio length (121.728 s); the project's video is
  121.726 s. edit_plan and workflow segments now accept an end up to **0.05 s** past the duration and clamp it
  (`editing.DURATION_TOLERANCE_S`, same rule in both places). The preview shows the first 60 s of longer edits instead of failing.
- **apply_cuts(segments=[]) = no cuts.** Keeps the whole source (captions/framing only); the way back to an uncut edit.
  Tool description and workflow_guide say so.
- **Near-cut lost words get a focused second opinion.** On the owner's file the full 2-minute edited ASR heard
  "means a friend of a friend" where the source is "means [um cut] right a friend": 'right' starts 0.01 s after the cut,
  so it is (correctly) treated as possibly clipped. A focused Transcriber pass on the SAME edited audio, 4 s each side
  (`asr` stage now takes optional `start_s`/`end_s`, max 60 s), heard "that mean right friend of a friend". A near-cut word is
  cleared only when the focused pass hears it **in place** (aligned to its own position, not merely somewhere in the window);
  cleared words are listed under `words_near_cuts_heard_on_local_recheck` with the job id. Otherwise the gate still fails.
  Measured on the source audio: the removed 38.39-39.17 span alone transcribes as noise ("Thanks."), the kept 39.17-40.08
  span alone as "Right.".
- **Preview ENOMEM on 1080x1920 60 fps.** The low-res preview trimmed full-size frames and scaled after concat; concat
  queues the later segment's frames while the first plays, so ffmpeg peaked at 5.1 GB RSS and failed under its 1 GiB
  address-space limit ("native media processing failed"). It now scales to 270x480 once, then splits and trims
  (85 MB peak, same output).
- Tests: test_filler_cut_never_overlaps_adjacent_words, test_near_cut_word_cleared_only_when_local_recheck_hears_it_in_place,
  test_portrait_preview_scales_before_segment_trims, test_edit_asr_variance_far_from_cuts_does_not_fail_the_gate,
  test_edit_real_lost_word_next_to_a_cut_fails_the_gate, test_collapsed_alignment_words_are_kept_and_bounded_by_neighbours,
  test_delivery_asr_variance_passes_but_many_or_clustered_losses_fail, test_edit_plan_tolerates_audio_slightly_longer_than_video,
  test_empty_cut_list_keeps_the_whole_source. 51/51 in the image; test_audio_gate.py passes.
- Upgrading: projects and start_edit/apply_cuts runs live in the app data volume and survive the update. Re-run start_edit
  to get the fixed (unpadded) proposals; the import does not need repeating.
- Real file: verified with `scripts/e2e-real-source.py --real-source` (owner's exact 812 MB bytes; Files + real
  Speaches Transcriber + this image, translated Runtipi recipes, 4 CPUs, MCP only). import_file 484 s; start_edit 114 s
  (420 words; proposals 33.42-33.59 and 38.39-39.17, no neighbour overlap); apply_cuts(proposed) 63 s: 0.95 s removed,
  dialogue gate **pass** ('right' cleared by the focused re-check; 10 far-from-cut words listed as ASR variance), preview
  rendered; apply_cuts([]) 56 s, gate pass; render_final({}) 779 s (final-render phase 710 s): 1080x1920 H.264 60 fps,
  121.73 s, saved to `Videos/Edited/hormozi advice 7-edited-e19abd4f.mp4`, delivery gate **pass** (2 scattered ASR-variance
  words, limit 21; min source-region correlation 0.99954). Container memory.peak 3.68 GB (10 GiB limit).

# Release: 0.6.3-testing (portrait 1080p fix)

- Fix: every portrait 1080x1920 H.264 source was rejected with "native media processing failed", including the app's own conversion of a 4K iPhone recording. H.264 pads 1080 to 1088 coded columns, which exceeded the decoder's 2,073,600 max_pixels. The decoder limit now allows only that block padding; the 1080p display-area limit in probe() is unchanged.
- Regression test: a 1080x1920 H.264 upload passes probe and creates a project.
- Verified on the owner's real file: 121.7 s iPhone 4K60 HEVC HLG MP4, 9 streams, 812 MB.

# Release: 0.6.1-testing (iPhone uploads)

- Uploads now accept iPhone `.mov` files (QuickTime brand `qt`, up to 8 tracks, self-reference `alis` drefs). They are always converted to a plain MP4 edit source; the edit source itself stays MP4-only.
- iPhone HDR (HLG/PQ) video is tone-mapped to SDR BT.709 during that conversion, and the extra timecode/metadata tracks are dropped. If several audio tracks exist, AAC is preferred.
- `POST /v1/projects` accepts `Content-Type: video/quicktime` as well as `video/mp4`.
- Upload page: the token field no longer overflows on phones.
- New unit test: an iPhone-style HEVC HLG `.mov` with rotation and a timecode track uploads and converts to H.264 SDR MP4. 36/36 unit tests pass in the image.

# Release: 0.6.0-testing (piece 3 of 3: motion graphics, inserts, multi-setup reframing)

## What this release is
DeFleur Video bundles James DeFleur's DeFleur Video plugin files unchanged (`defleur/` → `/opt/defleur`; upstream commit `30768288eb1308b18216a5df5eb4648fbce3e55b`; plugin.json declares MIT; redistributed with the author's authorization, see NOTICE). With 0.6.0 every stage of his workflow is mapped (see WORKFLOW-PARITY.md). Hermes is the editor and motion author; the app never calls an LLM.

New in 0.6.0:
- **Motion graphics (James' defleur-motion).** MCP tools `submit_motion`, `create_asset_upload`, `capture_motion` ('smoke' | 'proof') and `render_final(project_id, {'motion': true})`. Hermes uploads a project-local HTML/SVG/GSAP composition and James' visual plan; the app generates `defleur/ledger.js` (window.sourceFrameForOutputFrame from the locked source-frame map) and vendors GSAP 3.15.0 (`defleur/gsap.min.js`, exact npm pin; Webflow standard no-charge license, commercial use allowed). `workflow_guide.motion_contract` gives Hermes the condensed contract: renderFrame(t), #live, sourceFrameForOutputFrame, visualMode, captionSuppressed, explanatory-beat rules, smoke → proof → full sequence.
- **Capture through the shared Browser app.** James' `capture.cjs` minimally adapted (`capture/capture-remote.cjs`, diff and hashes in NOTICE): `puppeteer.connect` to `BROWSER_URL` (default `http://browser:9222`), project served on a per-capture random-token URL on the internal network only, every non-project request aborted and recorded. His frame selection and reverse-seek determinism check are unchanged. Node 22 + puppeteer-core 25.12.0 from a pinned lockfile; no Chromium in this image.
- **Fullscreen inserts / B-roll** (`plan.inserts`, media via one-time asset upload URLs, recorded as crop-ledger `fullscreen_exceptions`).
- **Multi-setup reframing:** `preview_framing` + `framing` option: forced setup breaks and per-segment speaker targets (largest/left/right/center), one fixed crop and face audit per setup.
- **Motion pixel checks** (`motion_frames.py check`): motion only inside planned windows, inserts replace the live frame, captions burned exactly where caption_layer draws a cue and absent where suppressed; failures named in the delivery report.
- **Limits:** mem 10 GiB (was 1.5 GB; 3x the measured 2.97 GiB peak of a 2-minute motion render), no CPU cap, 2048 pids, 1 GB shm; uploads up to 20 min / 8 GiB / 4K (normalized to 1080p with provenance); output up to 6 min. Jobs check free disk and app memory first and fail with a plain message. `capabilities` reports host RAM, free disk, per-job estimates and Browser reachability with the exact fix. Frame directories are deleted right after encode.
- **Settings:** new optional `BROWSER_URL` (default `http://browser:9222`) next to `TRANSCRIBER_URL`.
- **Safer cut proposals:** pauses are proposed only when measured near-silent; gaps with sound go to `untranscribed_sound` (review, never proposed); `apply_cuts` measures every cut (`cut_sound_check`, override `owner_approved_sound: true`); fillers and ASR spelling variants are reported separately from lost words. `render_final` reports `stage_seconds` and `final_render_phase_seconds`.
- Without a motion submission `render_final` works exactly as in 0.5.0 and needs no Browser.

## Verification (local, 2026-10-07)
Host: 4 vCPU, 15 GiB RAM, no GPU. All runs are MCP-only against the translated Runtipi recipes (Transcriber + Browser + DeFleur Video on one network).

**Unit and container tests:** `npm test` 42/42, `npx tsc --noEmit` clean. `sh images/defleur-video/test-container.sh`: 35/35 unit tests and James' `test_audio_gate.py` pass inside the image at 10 GiB / 2048 pids. Lifecycle smoke, `e2e-video-audio.py`, `e2e-video-mcp.py` and the short `e2e-video-motion.py` pass (CI runs these four).

**Bug found and fixed on long sources.** On the old looped 180 s fixture, `apply_cuts` removed 68.2 s where about 38 s was expected. We measured every applied cut against the file's speech level (median aligned-word loudness, −23.2 dBFS; a 10 ms frame louder than level − 15 dB counts as speech-like, transcribed filler spans excluded):
- 11 of the 31 proposed "pause" cuts contained speech-like audio, 32.7 s in total. The worst was the 40.5 s "trailing silence": the source transcript stopped at 138.9 s while speech went on to 180 s. Whisper had skipped repeated sentences, and the app treated the gap as silence.
- The lost-word list on that looped fixture was mostly re-transcription variance on repetitive audio. Only 9 of the 44 "lost" words were within 0.4 s of a cut. The real damage was speech that was never transcribed, so a transcript-based word check can never see it.

The fixes:
- `start_edit` proposes a pause only after measuring it near-silent (10 ms RMS envelope from `energy.py`). Gaps with sound go to a separate `untranscribed_sound` list for the owner to review and are never proposed.
- Pause cuts keep at least 0.15 s from aligned words and 0.1 s past any audible tail or onset (level − 30 dB, or noise floor + 6 dB). The first varied run had clipped the quiet "ts" of "pots" and the soft onset of "Write".
- `apply_cuts` measures every cut, including hand-written ones (`cut_sound_check`). A cut with more than 0.06 s of unexplained speech-like audio fails the reported dialogue gate with a plain message ("cut 12.40-13.90 s contains about 1.2 s of speech-like audio…") unless the cut carries `owner_approved_sound: true`.
- Fillers (um/uh/er/oh/ah…) are diffed separately (`fillers_heard_in_edit_only`, `fillers_in_source_only`). Near-identical ASR spellings (e.g. trellis/trellies; both words at least 4 letters and edit distance ≤ 0.34 or the same phonetic key) go to `asr_spelling_variants`. Any other lost content word still fails both gates. James' `audio_gate.py` is unchanged.

**Varied 3-minute run (local only, `e2e-video-motion.py --long 180`).** The fixture is a non-repetitive 130.7 s Kokoro (af_heart) script (`scripts/fixtures/video-long-script.json`) with 5 "Um," fillers and 4 pauses of 1 s, muxed with the real-face 1080p picture. It is synthesized once and cached. Result: **pass**.
- **Edit:** 25 proposed cuts removed 11.17 s, leaving 119.54 s. Every cut is near-silent: the loudest 20 ms frame in a non-filler cut is −61 dBFS, 0.04 s of speech-like audio in total, and `cut_sound_check` passes. `untranscribed_sound` was empty. 0 content words were lost. The cut audit and dialogue gate pass.
- **Removed vs expected:** the harness's rough estimate was 5.4 s (silencedetect −45 dB silences ≥ 0.5 s, each shortened to 0.5 s, plus the fillers). The app removed 11.2 s because it also trims shorter TTS gaps between aligned words that measure silent. We accept this as a faithful edit: no cut contains speech.
- **Fillers:** 3 of the 5 scripted ums were transcribed and cut. One um was heard only in the re-transcribed edit: the source ASR omitted it, so it stayed in, which is the safe direction. It is reported under `fillers_heard_in_edit_only`, not as an added word.
- **Added words:** `words_added_vs_source` listed 7 common words (good, today, the, a, never, on, there). The edit only removes audio, and every cut measures silent, so these come from the Transcriber transcribing the source and the edit differently. The edit inserted no new speech. The script itself has these words at the same counts as the source ASR, so the extras are alignment/segmentation variance between the two ASR passes, not content. The final MP4 from this run was not kept, so no third, independent transcription of the final video was made; the delivery gate's own final-vs-edited comparison found 0 lost or added words.
- **Final:** 1080×1920 H.264 + AAC, 3587 frames, 119.54 s, 59.3 MB. Independent ffprobe and an `ffmpeg -xerror` full decode pass. The delivery gate passes with 0 words lost vs the edited audio (1 spelling variant, trellis/trellies).
- **Picture:** 2 fixed-crop setups ([649,0,606,1080] and [637,0,606,1080]) with faces inside the crop on all samples. 79 caption cues (355 words) show on 3435 frames. 1 GSAP explanatory beat with captions suppressed exactly where declared, and 1 fullscreen B-roll insert (an independent face check finds no face mid-insert and a face on live frames). The motion pixel check passes: no motion outside planned windows, and the encode matches the capture. The capture made 0 non-local requests, and 12 reverse-seek frames were byte-identical.
- **Memory (cgroup memory.peak):** video app 2.97 GiB, Browser 0.70 GiB. The limits are now video 10 GiB (≥ 3× peak; it was 8 GiB) and Browser 6 GiB (already above 3× its peak).
- **Wall time:** 1159 s in total. Upload 1.3 s, start_edit 35 s, apply_cuts 39 s, preview_framing 9 s, capture smoke 53 s, capture proof 20 s, render_final 971 s.
- **render_final breakdown:** full motion capture in the Browser 679 s (3587 frames, about 0.19 s per frame, single page), James' `encode.py` (captions + x264 `medium` CRF 18, 4 threads) 130 s, motion pixel check 41 s, `encode.py --verify-only` 20 s, full decode + framemd5 + audio regions 17 s, setup 62 s, final ASR 12 s, final acoustic scan 9 s, delivery gate 0.4 s.
- **Expected time:** with motion, render_final takes about 8 min per output minute on this 4-vCPU host, and about 70% of that is the frame-by-frame Browser capture. Without motion (live footage + captions) there is no capture, so expect about 1.5–2 min per output minute. We found no cheap fix: capture.cjs's one-page sequential seek is James' determinism contract, and `encode.py` is his unchanged helper.

## Remaining gaps (honest)
- VFR sources are re-encoded to CFR on upload instead of James' PTS-to-output-frame ledger (`vfr-ledger` mode).
- The silence check is an energy threshold, not a trained VAD: loud room noise or music in a gap shows up as `untranscribed_sound` (safe: not cut), and very quiet speech under level - 15 dB could still be proposed as a pause. The owner listening to the edit remains the final check.
- ASR (faster-whisper small) can still omit fillers; an omitted filler stays in the edit and is reported, not cut.
- Full motion capture is ~0.19 s per frame in one Browser page (~8 min of render per output minute with motion on 4 vCPU). The 3-minute run is local only; CI runs the short e2e scripts.
- Taste (does a beat explain well, phone readability) is not checked.
