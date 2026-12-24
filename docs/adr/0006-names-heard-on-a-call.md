# 0006. Match a name by its sound only together with the birth date and the phone on file
- Status: Accepted
- Date: 2026-12-24

## Context
`find_patient` compared the full name letter by letter. On a call nobody types the name: the
voice model hears it and picks a spelling. In a live test it wrote "Marlowe" for a patient on file
as "Marlow", found nobody, and registered the caller as a new patient without their appointment.
Another caller was asked for the same phone number a dozen times, because the number was only
used to tell namesakes apart. Acting on the wrong patient is worse than either, so a looser
match on the name alone is not an option.

## Decision
Exact name and birth date identify a patient, as before. A name in another spelling of the same
sound (`receptionist.names`) also does, but only when the birth date and the phone number on file
match too, and only when exactly one patient fits. Registering uses the same match, so it returns
the patient on file instead of a second record. In every other case the answer is `not_found`
with the same advice, whatever is on file: ask the caller to spell the name, and try again with
those letters.

## Alternatives considered
- Similarity by edit distance: also accepts "Erin" for "Eric", who can be twins with one birth
  date and one phone.
- Telling the agent that a similar name is on file: tells a stranger who is a patient.
- Birth date and phone without the name: a phone number and birthday are shared in families.

## Consequences
- The rules for spellings are few and English. Names they don't cover are found by spelling them.
- A caller whose name is spelled another way needs one more question, the phone number.
