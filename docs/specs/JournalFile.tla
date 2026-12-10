------------------------------ MODULE JournalFile ------------------------------
(* One run's History file (wick/journal.py) and everything in Wick that writes it:
   - the job's RunWriter appends a line per file (several worker threads);
   - Undo appends an "undo" line (mark_undone);
   - "Remove from History" (forget_files) reads the file, drops some files' lines and puts the rest back
     (write a copy, then os.replace).
   Invariant: no line is lost unless it was meant to be dropped, and every line someone wrote is either in the file
   or about a dropped file. With Locked = FALSE (as before: each writer opens the file on its own) TLC finds the
   lost update; with Locked = TRUE (one lock per History file, wick.journal._file_lock) it holds for every
   interleaving of the bounded model. *)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS Writers,   \* the job's worker threads, e.g. {w1, w2}
          Records,   \* lines a worker may append, e.g. {r1, r2}
          Drop,      \* the lines "Remove from History" drops (subset of Records \cup {"undo"})
          Locked     \* TRUE: every writer takes the file's lock

Lines == Records \cup {"undo"}

VARIABLES file,      \* the lines in the file, in order
          written,   \* every line anyone appended
          fstate,    \* the forgetter: "idle" | "read" (holds a copy) | "done"
          copy,      \* what it read
          owner      \* who holds the lock ("none" if free)

vars == <<file, written, fstate, copy, owner>>

Range(s) == {s[i] : i \in 1..Len(s)}
Filter(s) == SelectSeq(s, LAMBDA l : l \notin Drop)

Init == /\ file = <<>> /\ written = {} /\ fstate = "idle" /\ copy = <<>> /\ owner = "none"

Free(who) == ~Locked \/ owner \in {"none", who}

\* A worker appends one record in one step (one write() of a whole line, O_APPEND), under the lock if Locked.
AppendRecord(w, r) == /\ r \notin written
                /\ Free(w)
                /\ file' = Append(file, r) /\ written' = written \cup {r}
                /\ UNCHANGED <<fstate, copy, owner>>

Undo == /\ "undo" \notin written /\ written # {}
        /\ Free("undo")
        /\ file' = Append(file, "undo") /\ written' = written \cup {"undo"}
        /\ UNCHANGED <<fstate, copy, owner>>

\* forget_files: take the lock (if Locked), read, ..., write the filtered copy back, let go.
ForgetRead == /\ fstate = "idle" /\ Free("forget")
              /\ fstate' = "read" /\ copy' = file
              /\ owner' = IF Locked THEN "forget" ELSE owner
              /\ UNCHANGED <<file, written>>

ForgetWrite == /\ fstate = "read"
               /\ file' = Filter(copy) /\ fstate' = "done"
               /\ owner' = IF Locked THEN "none" ELSE owner
               /\ UNCHANGED <<written, copy>>

Next == \/ \E w \in Writers, r \in Records : AppendRecord(w, r)
        \/ Undo \/ ForgetRead \/ ForgetWrite

Spec == Init /\ [][Next]_vars

TypeOK == /\ Range(file) \subseteq Lines /\ written \subseteq Lines
          /\ fstate \in {"idle", "read", "done"}

\* Nothing that was written is missing, except what was meant to be dropped (and only once the drop happened).
NoLostLine == \A l \in written : l \in Range(file) \/ (l \in Drop /\ fstate = "done")
\* Each line at most once (appends never duplicate, the rewrite never resurrects).
NoDuplicate == \A i, j \in 1..Len(file) : i # j => file[i] # file[j]
=============================================================================
