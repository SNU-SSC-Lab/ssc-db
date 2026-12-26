-- PostgreSQL lets PUBLIC execute every new function. That default is global, and a per-schema default
-- can only add to it, so the `in schema ssc` revoke in 0001 has no effect on later functions.
-- This one names no schema. It covers every function that the role applying this file creates later,
-- in any schema of this database, so each function needs its own grant.
alter default privileges revoke execute on functions from public;
