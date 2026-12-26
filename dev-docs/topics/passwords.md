# Passwords

**In one minute.** `password=` takes one password, a list to try in order, or a function
that is asked when nothing else fits. A program should not have to know which password
belongs to which member, and should never get garbage because a weak check let the wrong
one through. Most of this page is about the second part. The code is
`internal/password.py` (which candidate comes next) and `internal/password_confirm.py`
(is it the right one), and the same loop serves archivey's readers and
[plugins](../../docs/adding-a-format.md). Users read
[`docs/opening.md`](../../docs/opening.md#passwords).

## Guarantees

What callers may rely on, with why each rule is worth keeping. The rows are the
contract. Rows also stated in `docs/opening.md` change only together with that page.
Everything else on this page describes how it works today and may change. How strong
each format's own check is, is on its page in [`formats/`](../formats/README.md).

| Guarantee | Why |
| --- | --- |
| Passwords are tried in this order: those that already worked in this archive, the rest of the list as given, then the function, again and again until it gives `None` | Most archives use one password, so the second member costs one try. A person is asked last |
| The members of one archive can have different passwords. Each gets the one that fits it, in a one-pass read too | Archives are added to over years, and a pass cannot go back |
| The function gets a `PasswordRequest` with the member, or `None` for an encrypted member list, and the number of the attempt | It can show what is being opened, and say "wrong, try again" |
| An answer that failed for a member is not decoded again for it. The function is asked again, and after three repeated answers in a row that counts as giving up | A function that always returns the same string would loop for good |
| **An exception from the function ends the call and reaches the caller as it is**, whatever its type, and is never taken for damage or for one member's failure, also under `on_problem="continue"`. The reader stays usable, except for a pass that it ended | It is how a person cancels. A cancelled prompt must not read as "this file is damaged" |
| No password that fits is `EncryptionError`. When a password failed only at the checksum of the data, the message says that the data may be damaged instead | Nobody can tell the two apart, and the caller should know |
| **With several passwords to choose from, a weak check never decides alone.** A password that passes it is tested on the data before it is used, as far as the format has something to test | A ZIP check lets 1 wrong password in 256 through. The caller would read noise, although the right one was in the list |
| That test uses a fixed amount of memory, whatever the member's size, and writes nothing to disk | Memory must not follow a number in the archive |
| Every password that is tried counts against `DecoderLimits.max_key_derivation_rounds`. A spent limit raises `ResourceLimitError`, and is not taken for a wrong password | Each try costs what the archive says it costs. Ending the list with "wrong password" would be a wrong answer |
| The data that is handed out is still checked at its end, however the password was chosen. A member of which only a part was read, under a password that nothing strong confirmed, reports `ENCRYPTED_MEMBER_UNVERIFIED` | The test is there to reject, and does not prove |
| One password function runs at a time for each reader, and a call on the same reader from inside it raises `ArchiveyUsageError` | Two prompts at once help nobody |

The limits of the last row, and what a function that starts a thread of its own gets,
are in [`concurrency.md`](concurrency.md).

## 1. How a password is confirmed

One test is run for each candidate. It has three answers:

| Answer | Meaning |
| --- | --- |
| `REJECTED` | It is wrong. Try the next |
| `CONFIRMED` | Something of 32 bits or more matched. Take it, and test no other |
| `INCONCLUSIVE` | It survived, and nothing strong was reached |

**What the test looks at**, cheapest first:

1. A check of the key itself, where the format has one. It confirms, and never rejects
   where writers may fill those bytes as they like. Padding is looked at last, since a
   crafted file can make a wrong key fit it.
2. The earliest stored checksum that covers at least 4 bytes. A solid folder's first
   member decides for the folder.
3. The decompressor. LZMA, bzip2, Deflate, Zstandard and LZ4 fail on noise soon. A
   filter never does, and a codec that nobody measured counts as one that does not.

**How far it goes.** At most 64 KiB of output and 1 MiB of input. The second number is
needed because bzip2 gives nothing before a whole block is in: 64 KiB of output took 905
KB. When the checksum is further on and the codec does not reject (stored data, PPMd,
Brotli), the test walks to the checksum anyway, because nothing else can tell. With no
checksum at all it stops at the limit.

**When several survive**, each in turn runs the full check to the checksum at the end,
whatever the codec, and the first that matches is taken. With nothing to check, the
first is taken. A single survivor runs the full check only when there is a function that
could still be asked, because it may be the password of another member. The function's
answers are tested one at a time. So a large member is read twice only when two
passwords both look right, or when the test could not rule one out and a function gave
it or could still be asked.

**A member from a pipe** can be read once. The test runs on a kept start of it, there is
no full check, and among several survivors the first is taken. Its own check at the end
of the read then decides.

**What is remembered.** A confirmed password joins the ones that worked. One that was
inconclusive joins only when there was no other choice.

## 2. Decisions

- **The function is never asked in advance**, not even to collect candidates, since a
  person may be behind it.
- **No password on `open()` or `read()`.** The list and the function cover it, and a
  pass has no call to put it in.
- **An inner archive does not get the outer one's password** (maintainer, 2026-12-15).
  See [archives inside archives](nested-archives.md).
- **The whole member is not stored to test it.** For a pipe that would allow the full
  check, at a cost the caller did not ask for. It may change.

What it costs a server when a crafted archive forces the slow way is in
[`threat-model.md`](../threat-model.md#7z-password-confirmation).

## 3. Verify

```bash
./scripts/test.sh tests/test_password.py tests/test_password_confirm.py \
    tests/test_zip_multipassword.py tests/test_sevenzip_password_confirm.py \
    tests/test_zip_pipe_encrypted.py tests/test_key_derivation_budget.py
```
