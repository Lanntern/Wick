------------------------------ MODULE PendingStart ------------------------------
(* The resume list of an unfinished job (wick/pending.py): a job file (its files) and a done list (ticked off as
   each finishes). A new job replaces both. The app can stop between any two disk writes (a crash, a restart).
   Invariant: what Wick would resume never skips a file of the job on disk that wasn't finished in that job.
   Tagged = FALSE is the old way (job file replaced, then the done list emptied: a crash in between lets the old
   job's ticks skip the new job's files). Tagged = TRUE is the new way (each tick carries its job's id; ticks of
   another job don't count, so the order of the writes doesn't matter). *)
EXTENDS Naturals, FiniteSets

CONSTANTS Files, Jobs, Tagged

VARIABLES job,      \* the job file on disk: [id, files], or the "none" record
          done,     \* the done list on disk: a set of [id, file] (id ignored when not Tagged)
          ticked,   \* ground truth: [id, file] pairs that really finished
          pc,       \* where the app is in starting job n: "idle" | "wrote_job"
          next      \* the next job id to start

NoJob == [id |-> 0, files |-> {}]
Init == /\ job = NoJob /\ done = {} /\ ticked = {} /\ pc = "idle" /\ next = 1

\* Start a job: replace the job file (one atomic os.replace) ...
StartJob(fs) == /\ pc = "idle" /\ next \in Jobs /\ fs # {}
                /\ job' = [id |-> next, files |-> fs] /\ pc' = "wrote_job" /\ next' = next + 1
                /\ UNCHANGED <<done, ticked>>
\* ... then empty the done list.
ClearDone == /\ pc = "wrote_job" /\ done' = {} /\ pc' = "idle" /\ UNCHANGED <<job, ticked, next>>

\* A file of the current job finishes and is ticked off (only once the job is fully started).
Tick(f) == /\ pc = "idle" /\ job.id # 0 /\ f \in job.files
           /\ done' = done \cup {[id |-> job.id, file |-> f]}
           /\ ticked' = ticked \cup {[id |-> job.id, file |-> f]}
           /\ UNCHANGED <<job, pc, next>>

\* The app stops here and starts again: whatever step was in progress never happens.
Crash == /\ pc' = "idle" /\ UNCHANGED <<job, done, ticked, next>>

Next == \/ \E fs \in SUBSET Files : StartJob(fs)
        \/ ClearDone \/ Crash \/ \E f \in Files : Tick(f)

Spec == Init /\ [][Next]_<<job, done, ticked, pc, next>>

\* What load() counts as done for the job on disk.
Counted == IF Tagged THEN {d.file : d \in {x \in done : x.id = job.id}} ELSE {d.file : d \in done}

\* load() never skips a file that wasn't finished in this job.
NoFileSkipped == \A f \in job.files \cap Counted : [id |-> job.id, file |-> f] \in ticked
=============================================================================
