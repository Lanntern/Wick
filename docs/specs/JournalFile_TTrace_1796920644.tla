---- MODULE JournalFile_TTrace_1796920644 ----
EXTENDS Sequences, TLCExt, JournalFile, Toolbox, Naturals, TLC, JournalFile_TEConstants

_expression ==
    LET JournalFile_TEExpression == INSTANCE JournalFile_TEExpression
    IN JournalFile_TEExpression!expression
----

_trace ==
    LET JournalFile_TETrace == INSTANCE JournalFile_TETrace
    IN JournalFile_TETrace!trace
----

_inv ==
    ~(
        TLCGet("level") = Len(_TETrace)
        /\
        owner = ("none")
        /\
        fstate = ("done")
        /\
        file = (<<r2, r3, "undo">>)
        /\
        copy = (<<r1, r2, r3, "undo">>)
        /\
        written = ({r1, r2, r3, "undo"})
    )
----

_init ==
    /\ fstate = _TETrace[1].fstate
    /\ owner = _TETrace[1].owner
    /\ file = _TETrace[1].file
    /\ copy = _TETrace[1].copy
    /\ written = _TETrace[1].written
----

_next ==
    /\ \E i,j \in DOMAIN _TETrace:
        /\ \/ /\ j = i + 1
              /\ i = TLCGet("level")
        /\ fstate  = _TETrace[i].fstate
        /\ fstate' = _TETrace[j].fstate
        /\ owner  = _TETrace[i].owner
        /\ owner' = _TETrace[j].owner
        /\ file  = _TETrace[i].file
        /\ file' = _TETrace[j].file
        /\ copy  = _TETrace[i].copy
        /\ copy' = _TETrace[j].copy
        /\ written  = _TETrace[i].written
        /\ written' = _TETrace[j].written

\* Uncomment the ASSUME below to write the states of the error trace
\* to the given file in Json format. Note that you can pass any tuple
\* to `JsonSerialize`. For example, a sub-sequence of _TETrace.
    \* ASSUME
    \*     LET J == INSTANCE Json
    \*         IN J!JsonSerialize("JournalFile_TTrace_1796920644.json", _TETrace)

=============================================================================

 Note that you can extract this module `JournalFile_TEExpression`
  to a dedicated file to reuse `expression` (the module in the 
  dedicated `JournalFile_TEExpression.tla` file takes precedence 
  over the module `JournalFile_TEExpression` below).

---- MODULE JournalFile_TEExpression ----
EXTENDS Sequences, TLCExt, JournalFile, Toolbox, Naturals, TLC, JournalFile_TEConstants

expression == 
    [
        \* To hide variables of the `JournalFile` spec from the error trace,
        \* remove the variables below.  The trace will be written in the order
        \* of the fields of this record.
        fstate |-> fstate
        ,owner |-> owner
        ,file |-> file
        ,copy |-> copy
        ,written |-> written
        
        \* Put additional constant-, state-, and action-level expressions here:
        \* ,_stateNumber |-> _TEPosition
        \* ,_fstateUnchanged |-> fstate = fstate'
        
        \* Format the `fstate` variable as Json value.
        \* ,_fstateJson |->
        \*     LET J == INSTANCE Json
        \*     IN J!ToJson(fstate)
        
        \* Lastly, you may build expressions over arbitrary sets of states by
        \* leveraging the _TETrace operator.  For example, this is how to
        \* count the number of times a spec variable changed up to the current
        \* state in the trace.
        \* ,_fstateModCount |->
        \*     LET F[s \in DOMAIN _TETrace] ==
        \*         IF s = 1 THEN 0
        \*         ELSE IF _TETrace[s].fstate # _TETrace[s-1].fstate
        \*             THEN 1 + F[s-1] ELSE F[s-1]
        \*     IN F[_TEPosition - 1]
    ]

=============================================================================



Parsing and semantic processing can take forever if the trace below is long.
 In this case, it is advised to uncomment the module below to deserialize the
 trace from a generated binary file.

\*
\*---- MODULE JournalFile_TETrace ----
\*EXTENDS IOUtils, JournalFile, TLC, JournalFile_TEConstants
\*
\*trace == IODeserialize("JournalFile_TTrace_1796920644.bin", TRUE)
\*
\*=============================================================================
\*

---- MODULE JournalFile_TETrace ----
EXTENDS JournalFile, TLC, JournalFile_TEConstants

trace == 
    <<
    ([owner |-> "none",fstate |-> "idle",file |-> <<>>,copy |-> <<>>,written |-> {}]),
    ([owner |-> "none",fstate |-> "idle",file |-> <<r1>>,copy |-> <<>>,written |-> {r1}]),
    ([owner |-> "none",fstate |-> "idle",file |-> <<r1, r2>>,copy |-> <<>>,written |-> {r1, r2}]),
    ([owner |-> "none",fstate |-> "idle",file |-> <<r1, r2, r3>>,copy |-> <<>>,written |-> {r1, r2, r3}]),
    ([owner |-> "none",fstate |-> "idle",file |-> <<r1, r2, r3, "undo">>,copy |-> <<>>,written |-> {r1, r2, r3, "undo"}]),
    ([owner |-> "forget",fstate |-> "read",file |-> <<r1, r2, r3, "undo">>,copy |-> <<r1, r2, r3, "undo">>,written |-> {r1, r2, r3, "undo"}]),
    ([owner |-> "none",fstate |-> "done",file |-> <<r2, r3, "undo">>,copy |-> <<r1, r2, r3, "undo">>,written |-> {r1, r2, r3, "undo"}])
    >>
----


=============================================================================

---- MODULE JournalFile_TEConstants ----
EXTENDS JournalFile

CONSTANTS w1, w2, r1, r2, r3

=============================================================================

---- CONFIG JournalFile_TTrace_1796920644 ----
CONSTANTS
    Writers = { w1 , w2 }
    Records = { r1 , r2 , r3 }
    Drop = { r1 }
    Locked = TRUE
    r2 = r2
    r3 = r3
    w1 = w1
    r1 = r1
    w2 = w2

INVARIANT
    _inv

CHECK_DEADLOCK
    \* CHECK_DEADLOCK off because of PROPERTY or INVARIANT above.
    FALSE

INIT
    _init

NEXT
    _next

CONSTANT
    _TETrace <- _trace

ALIAS
    _expression
=============================================================================
\* Generated on Thu Dec 10 16:37:24 UTC 2026