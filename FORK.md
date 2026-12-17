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
This mode disables public and whole-recording sharing even when previously
enabled in settings. The new text_share table is created at startup.

Owners use Share text in the transcript toolbar to grant, update or revoke
access for an existing account. Shared with me opens live, read-only text.
No public links, notification emails, directory search, notes or media.
Revoke prevents future reads. A recipient can still copy text already seen.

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
