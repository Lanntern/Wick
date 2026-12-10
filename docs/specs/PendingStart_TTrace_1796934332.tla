---- MODULE PendingStart_TTrace_1796934332 ----
EXTENDS Sequences, TLCExt, Toolbox, PendingStart, Naturals, TLC, PendingStart_TEConstants

_expression ==
    LET PendingStart_TEExpression == INSTANCE PendingStart_TEExpression
    IN PendingStart_TEExpression!expression
----

_trace ==
    LET PendingStart_TETrace == INSTANCE PendingStart_TETrace
    IN PendingStart_TETrace!trace
----

_inv ==
    ~(
        TLCGet("level") = Len(_TETrace)
        /\
        next = (3)
        /\
        pc = ("wrote_job")
        /\
        ticked = ({[id |-> 1, file |-> a]})
        /\
        job = ([id |-> 2, files |-> {a}])
        /\
        done = ({[id |-> 1, file |-> a]})
    )
----

_init ==
    /\ done = _TETrace[1].done
    /\ ticked = _TETrace[1].ticked
    /\ next = _TETrace[1].next
    /\ pc = _TETrace[1].pc
    /\ job = _TETrace[1].job
----

_next ==
    /\ \E i,j \in DOMAIN _TETrace:
        /\ \/ /\ j = i + 1
              /\ i = TLCGet("level")
        /\ done  = _TETrace[i].done
        /\ done' = _TETrace[j].done
        /\ ticked  = _TETrace[i].ticked
        /\ ticked' = _TETrace[j].ticked
        /\ next  = _TETrace[i].next
        /\ next' = _TETrace[j].next
        /\ pc  = _TETrace[i].pc
        /\ pc' = _TETrace[j].pc
        /\ job  = _TETrace[i].job
        /\ job' = _TETrace[j].job

\* Uncomment the ASSUME below to write the states of the error trace
\* to the given file in Json format. Note that you can pass any tuple
\* to `JsonSerialize`. For example, a sub-sequence of _TETrace.
    \* ASSUME
    \*     LET J == INSTANCE Json
    \*         IN J!JsonSerialize("PendingStart_TTrace_1796934332.json", _TETrace)

=============================================================================

 Note that you can extract this module `PendingStart_TEExpression`
  to a dedicated file to reuse `expression` (the module in the 
  dedicated `PendingStart_TEExpression.tla` file takes precedence 
  over the module `PendingStart_TEExpression` below).

---- MODULE PendingStart_TEExpression ----
EXTENDS Sequences, TLCExt, Toolbox, PendingStart, Naturals, TLC, PendingStart_TEConstants

expression == 
    [
        \* To hide variables of the `PendingStart` spec from the error trace,
        \* remove the variables below.  The trace will be written in the order
        \* of the fields of this record.
        done |-> done
        ,ticked |-> ticked
        ,next |-> next
        ,pc |-> pc
        ,job |-> job
        
        \* Put additional constant-, state-, and action-level expressions here:
        \* ,_stateNumber |-> _TEPosition
        \* ,_doneUnchanged |-> done = done'
        
        \* Format the `done` variable as Json value.
        \* ,_doneJson |->
        \*     LET J == INSTANCE Json
        \*     IN J!ToJson(done)
        
        \* Lastly, you may build expressions over arbitrary sets of states by
        \* leveraging the _TETrace operator.  For example, this is how to
        \* count the number of times a spec variable changed up to the current
        \* state in the trace.
        \* ,_doneModCount |->
        \*     LET F[s \in DOMAIN _TETrace] ==
        \*         IF s = 1 THEN 0
        \*         ELSE IF _TETrace[s].done # _TETrace[s-1].done
        \*             THEN 1 + F[s-1] ELSE F[s-1]
        \*     IN F[_TEPosition - 1]
    ]

=============================================================================



Parsing and semantic processing can take forever if the trace below is long.
 In this case, it is advised to uncomment the module below to deserialize the
 trace from a generated binary file.

\*
\*---- MODULE PendingStart_TETrace ----
\*EXTENDS IOUtils, PendingStart, TLC, PendingStart_TEConstants
\*
\*trace == IODeserialize("PendingStart_TTrace_1796934332.bin", TRUE)
\*
\*=============================================================================
\*

---- MODULE PendingStart_TETrace ----
EXTENDS PendingStart, TLC, PendingStart_TEConstants

trace == 
    <<
    ([next |-> 1,pc |-> "idle",ticked |-> {},job |-> [id |-> 0, files |-> {}],done |-> {}]),
    ([next |-> 2,pc |-> "wrote_job",ticked |-> {},job |-> [id |-> 1, files |-> {a, b}],done |-> {}]),
    ([next |-> 2,pc |-> "idle",ticked |-> {},job |-> [id |-> 1, files |-> {a, b}],done |-> {}]),
    ([next |-> 2,pc |-> "idle",ticked |-> {[id |-> 1, file |-> a]},job |-> [id |-> 1, files |-> {a, b}],done |-> {[id |-> 1, file |-> a]}]),
    ([next |-> 3,pc |-> "wrote_job",ticked |-> {[id |-> 1, file |-> a]},job |-> [id |-> 2, files |-> {a}],done |-> {[id |-> 1, file |-> a]}])
    >>
----


=============================================================================

---- MODULE PendingStart_TEConstants ----
EXTENDS PendingStart

CONSTANTS a, b

=============================================================================

---- CONFIG PendingStart_TTrace_1796934332 ----
CONSTANTS
    Files = { a , b }
    Jobs = { 1 , 2 , 3 }
    Tagged = FALSE
    b = b
    a = a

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
\* Generated on Thu Dec 10 20:25:32 UTC 2026