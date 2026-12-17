# Speakr lite fork

The release/0.12.2 branch starts from Speakr v0.12.2. Dockerfile.lite
reuses that immutable lite runtime and its generated CSS and JS. The application
and Jinja templates are built from this fork. Rebuild the generated assets
before changing their inputs. The release workflow tests the image and
publishes revision tags on the release branch. Deploy by digest.

## Text sharing

Set ENABLE_TEXT_SHARING=true only with a verified, single-provider SSO
deployment, password sign-in disabled and an explicit SSO domain list.
Keep account linking restricted to the original verified identity.
This mode disables public audio and whole-recording sharing even when previously
enabled in settings. The new text_share table is created at startup.

Owners use Share text in the transcript toolbar to grant, update or revoke
access for an existing account. Shared with me opens live, read-only text.
No notification emails, directory search, private notes or media.
Revoke prevents future reads. A recipient can still copy text already seen.

### Optional public text links

With text sharing enabled, set `ENABLE_PUBLIC_TEXT_LINKS=true` behind a
trusted HTTPS host. Keep the public recording switch off. Startup adds the
`public_text_link` table. Only verified owners with public sharing permission
can create links. Under **Share text**, select transcript, minutes or both,
then **Create public link** and **Copy link**. Anyone who can reach the site
and has the complete link can read the selected text and subsequent edits
without signing in. No link is generated automatically.

Links expire after seven days. **Revoke link** removes the grant immediately.
The recipient needs JavaScript. The browser sends the signed URL fragment
in a request header. Exclude that header and response bodies from logs.
Do not rewrite the host or strip the fragment when sharing. Owner transfers
and permission changes are checked on each read. Turning the feature off
blocks all link reads. Revoke grants before rollback if they must remain
invalid when the feature is enabled again.

### Optional audio on a new public link

Set `ENABLE_PUBLIC_LINK_AUDIO=true` alongside both text flags to offer
**Include audio** on new public links. The checkbox starts unchecked. The
additive `public_link_audio` table binds a grant to one link and one local
audio revision. Existing links and account grants remain text-only. Replacing
or deleting the audio stops playback. Private notes are excluded.

Native playback uses a four-hour Secure, HttpOnly, SameSite=Strict cookie
scoped to the player path. Exclude cookies from logs. Reopening a valid link
refreshes playback. Each range request rechecks expiry, permissions and
revocation. Recipients may save a copy. Disabling the flag stops audio reads
but keeps the selected text available. Revoke links to withdraw access
permanently before re-enabling the flag.

## Live microphone transcription

For the CPD lite portal, use one Gunicorn process with threads, the source
frontend modules (SPEAKR_JS_BUNDLE=false), ENABLE_SERVER_RECORDING_CHUNKS=true,
ASR_BASE_URL=http://127.0.0.1:9000 and ENABLE_LIVE_CAPTIONS=true. Enable
only after the matching dispatcher and worker support X-Speakr-Stream and
return aligned Fast words. Leave the switch off elsewhere. Restart the
portal with the switch off to roll back. There is no database migration.

Choose **New recording → Record → Microphone → Live transcript**.
The checkbox resets after each recording. Captions share the authenticated
recorder upload. They are not available offline, in incognito mode, on
resumed recordings or through a meeting bot. Read along above the notes
and scroll upwards to pause following. A quiet boundary after 1.5 seconds
or the quietest recent frame by six seconds ends a section. Queueing, model
load, inference and display refresh add latency. Words at cuts can be
misrecognised. Check the transcript before sharing.

Fast reuses a complete, aligned preview for the initial transcription.
The saved recording still goes through normal stitching and conversion.
Missing intervals, changed language, unsupported input, restart, queue
pressure or an expired session can require a full transcription. Reprocess
always starts fresh. Meeting runs MOSS over the audio for speaker labels.
Turn captions off for a single MOSS pass.

Caption text and alignment are temporary in the portal. An unsealed
session expires after a minute without polls, a sealed one after ten
minutes. The portal allows one active stream per account, five active
streams overall and 16 including finished previews. The final transcript
uses normal Speakr retention. No external speech service is introduced.

## Speaker names

An optional meeting adapter method speaker_activity(handle) provides
ordered, non-overlapping [start_seconds, end_seconds, display_name] triples.
A single process hands them to initial transcription, at most 32 meetings for
six hours. Restart, absent evidence and ambiguous timing leave labels alone.
No voice profile is enrolled. Display names are unverified and need review.

The optional vexa_activity.intervals reader accepts a single isolated, temporary
Vexa captured-signal v1 directory. It uses the MediaRecorder start in the
corresponding bot log as time zero and Teams or Zoom hint edges. Only expose
the resulting spans to the authenticated holder of that recording session.
Never publish or retain the raw tape. Changes to the capture format or a
platform layout may leave names unavailable. A meeting roster by itself
does not establish who spoke. Matching never grants access.

A Teams or Zoom tile can be a shared microphone. If several speaker labels
match one display name, they stay numbered even across separate windows.
Review and name these voices manually. The same rule applies to distinct
participants who share a display name.
