# Checkpoints

These 33 checkpoint names are frozen and used only by the test switch `HOPCOPY_TEST=checkpoint=NAME`, which stops the controller or endpoint process with exit 86 at the named moment.

| Name | Guards the moment | Route | Shape | Condition |
| --- | --- | --- | --- | --- |
| `ctl.request_saved` | Request map saved; no endpoint work yet | both | both | `--request-id` |
| `ctl.attempt_saved` | Attempt record created; nothing owned | both | both | |
| `ctl.credentials_saved` | Credential check result saved, before packing | R | both | |
| `ctl.work_recorded` | Work directories recorded as owned, not yet created | both | both | |
| `ctl.work_created` | Work directories created with markers, not yet saved as present | both | both | |
| `ep.pack_partial` | Sender has written part of the archive or the stream | both | dir | |
| `ctl.packed_done` | Archive complete at the sender; phase not saved | R | dir | |
| `ctl.packed_saved` | `packed` saved | R | both | |
| `ctl.check_recorded` | Visibility object recorded as owned, not yet written | R | both | nonce or first pair |
| `ctl.check_done` | Visibility proven and its object deleted; not saved | R | both | nonce or first pair |
| `ctl.upload_recorded` | Payload object recorded as owned; upload not called | R | both | |
| `ep.upload_partial` | Upload running on the sender; part of the object sent | R | both | |
| `ctl.upload_done` | Upload returned; not saved | R | both | |
| `ep.download_partial` | Download running on the receiver; part of the object received | R | both | |
| `ep.unpack_partial` | Receiver has written part of the private stage | both | dir | |
| `ep.file_partial` | Receiver has written part of a single file in its work directory | D | file | |
| `ctl.transfer_done` | Bytes complete in the receiver's work directory; phase not saved | both | both | |
| `ctl.transferred_saved` | `transferred` saved | both | both | |
| `ctl.verified_done` | Receiver verified; phase not saved | both | both | |
| `ctl.verified_saved` | `verified` saved | both | both | |
| `ep.intent_written` | Intent written; destination untouched | both | both | |
| `ep.reserved` | Empty reservation directory created; not recorded in the intent | both | dir | reservation method |
| `ep.reservation_recorded` | Reservation recorded; stage not renamed | both | dir | reservation method |
| `ep.parked` | Verified file renamed into the destination directory under its park name; not linked | both | file | park-link method |
| `ep.published_unreceipted` | Rename or link done; receipt not written; under `park_link`, the park name may remain | both | both | |
| `ep.receipt_written` | Receipt written; reply not sent | both | both | |
| `ctl.published_done` | Endpoint reported publication; phase not saved | both | both | |
| `ctl.published_saved` | `published` saved | both | both | |
| `ctl.relay_deleted` | Relay objects deleted; not saved | R | both | |
| `ep.tombstoned` | A work directory renamed aside under its lock; not deleted | both | both | |
| `ep.marker_last` | A work directory emptied except its owner marker | both | both | |
| `ctl.cleaned_done` | Work directories removed; phase not saved | both | both | |
| `ctl.cleaned_saved` | `cleaned` saved; journal line not written | both | both | |
