--
-- PostgreSQL database dump
--

-- Dumped from database version 14.18 (Homebrew)
-- Dumped by pg_dump version 14.18 (Homebrew)

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

--
-- Name: auth; Type: SCHEMA; Schema: -; Owner: sidewit
--

CREATE SCHEMA auth;


ALTER SCHEMA auth OWNER TO sidewit;

--
-- Name: address; Type: TYPE; Schema: public; Owner: sidewit
--

CREATE TYPE public.address AS (
	street text,
	zip text
);


ALTER TYPE public.address OWNER TO sidewit;

--
-- Name: mood; Type: TYPE; Schema: public; Owner: sidewit
--

CREATE TYPE public.mood AS ENUM (
    'ok',
    'it''s; fine',
    '슬픔'
);


ALTER TYPE public.mood OWNER TO sidewit;

--
-- Name: score; Type: DOMAIN; Schema: public; Owner: sidewit
--

CREATE DOMAIN public.score AS integer
	CONSTRAINT score_check CHECK ((VALUE >= 0));


ALTER DOMAIN public.score OWNER TO sidewit;

--
-- Name: next(integer); Type: FUNCTION; Schema: public; Owner: sidewit
--

CREATE FUNCTION public.next(x integer) RETURNS integer
    LANGUAGE sql
    BEGIN ATOMIC
 SELECT
         CASE
             WHEN (x > 0) THEN (x + 1)
             ELSE NULL::integer
         END AS "case";
 SELECT (x + 2);
END;


ALTER FUNCTION public.next(x integer) OWNER TO sidewit;

--
-- Name: touch(); Type: FUNCTION; Schema: public; Owner: sidewit
--

CREATE FUNCTION public.touch() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    NEW.created_at := now(); -- a comment with a ' in it
    RETURN NEW;
END;
$$;


ALTER FUNCTION public.touch() OWNER TO sidewit;

SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: accounts; Type: TABLE; Schema: auth; Owner: sidewit
--

CREATE TABLE auth.accounts (
    id uuid NOT NULL,
    email text
);


ALTER TABLE auth.accounts OWNER TO sidewit;

--
-- Name: events; Type: TABLE; Schema: public; Owner: sidewit
--

CREATE TABLE public.events (
    id bigint NOT NULL,
    kind text,
    CONSTRAINT events_kind_check CHECK ((kind = ANY (ARRAY['a'::text, 'b'::text])))
);


ALTER TABLE public.events OWNER TO sidewit;

--
-- Name: clicks; Type: TABLE; Schema: public; Owner: sidewit
--

CREATE TABLE public.clicks (
    url text
)
INHERITS (public.events);


ALTER TABLE public.clicks OWNER TO sidewit;

--
-- Name: orders; Type: TABLE; Schema: public; Owner: sidewit
--

CREATE TABLE public.orders (
    id bigint NOT NULL,
    user_id bigint NOT NULL,
    created_by uuid,
    status character varying(20) NOT NULL,
    channel text,
    amount numeric(12,2),
    tax numeric GENERATED ALWAYS AS ((amount * 0.1)) STORED,
    tags text[] DEFAULT '{}'::text[],
    created_at timestamp with time zone DEFAULT now(),
    CONSTRAINT orders_amount_check CHECK ((amount > (0)::numeric)),
    CONSTRAINT orders_channel_check CHECK (((channel IS NULL) OR (channel = ANY (ARRAY['web'::text, 'app'::text])))),
    CONSTRAINT orders_status_check CHECK (((status)::text = ANY ((ARRAY['PAID'::character varying, 'SENT'::character varying])::text[]))),
    CONSTRAINT short_status CHECK ((((status)::text = ANY ((ARRAY['PAID'::character varying, 'SENT'::character varying])::text[])) AND (length((status)::text) < 5)))
)
WITH (fillfactor='70');


ALTER TABLE public.orders OWNER TO sidewit;

--
-- Name: TABLE orders; Type: COMMENT; Schema: public; Owner: sidewit
--

COMMENT ON TABLE public.orders IS 'orders; "all" of them
\d+ is not a psql command here';


--
-- Name: CONSTRAINT short_status ON orders; Type: COMMENT; Schema: public; Owner: sidewit
--

COMMENT ON CONSTRAINT short_status ON public.orders IS 'x';


--
-- Name: orders_id_seq; Type: SEQUENCE; Schema: public; Owner: sidewit
--

CREATE SEQUENCE public.orders_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


ALTER TABLE public.orders_id_seq OWNER TO sidewit;

--
-- Name: orders_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: sidewit
--

ALTER SEQUENCE public.orders_id_seq OWNED BY public.orders.id;


--
-- Name: orders_archive; Type: TABLE; Schema: public; Owner: sidewit
--

CREATE TABLE public.orders_archive (
    id bigint DEFAULT nextval('public.orders_id_seq'::regclass) NOT NULL,
    user_id bigint NOT NULL,
    created_by uuid,
    status character varying(20) NOT NULL,
    channel text,
    amount numeric(12,2),
    tax numeric GENERATED ALWAYS AS ((amount * 0.1)) STORED,
    tags text[] DEFAULT '{}'::text[],
    created_at timestamp with time zone DEFAULT now(),
    CONSTRAINT orders_amount_check CHECK ((amount > (0)::numeric)),
    CONSTRAINT orders_channel_check CHECK (((channel IS NULL) OR (channel = ANY (ARRAY['web'::text, 'app'::text])))),
    CONSTRAINT orders_status_check CHECK (((status)::text = ANY ((ARRAY['PAID'::character varying, 'SENT'::character varying])::text[]))),
    CONSTRAINT short_status CHECK ((((status)::text = ANY ((ARRAY['PAID'::character varying, 'SENT'::character varying])::text[])) AND (length((status)::text) < 5)))
);


ALTER TABLE public.orders_archive OWNER TO sidewit;

--
-- Name: CONSTRAINT short_status ON orders_archive; Type: COMMENT; Schema: public; Owner: sidewit
--

COMMENT ON CONSTRAINT short_status ON public.orders_archive IS 'x';


--
-- Name: paid_orders; Type: VIEW; Schema: public; Owner: sidewit
--

CREATE VIEW public.paid_orders AS
 SELECT orders.id
   FROM public.orders
  WHERE ((orders.status)::text = 'PAID'::text);


ALTER TABLE public.paid_orders OWNER TO sidewit;

--
-- Name: readings; Type: TABLE; Schema: public; Owner: sidewit
--

CREATE TABLE public.readings (
    id bigint NOT NULL,
    at date NOT NULL,
    value numeric
)
PARTITION BY RANGE (at);


ALTER TABLE public.readings OWNER TO sidewit;

--
-- Name: readings_2024; Type: TABLE; Schema: public; Owner: sidewit
--

CREATE TABLE public.readings_2024 (
    id bigint NOT NULL,
    at date NOT NULL,
    value numeric
);


ALTER TABLE public.readings_2024 OWNER TO sidewit;

--
-- Name: users; Type: TABLE; Schema: public; Owner: sidewit
--

CREATE TABLE public.users (
    id bigint NOT NULL,
    name character varying(50) NOT NULL,
    gender character(1),
    mood public.mood DEFAULT 'ok'::public.mood,
    home public.address,
    points public.score,
    CONSTRAINT users_gender_check CHECK ((gender = ANY (ARRAY['F'::bpchar, 'M'::bpchar])))
);


ALTER TABLE public.users OWNER TO sidewit;

--
-- Name: users_id_seq; Type: SEQUENCE; Schema: public; Owner: sidewit
--

ALTER TABLE public.users ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.users_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: readings_2024; Type: TABLE ATTACH; Schema: public; Owner: sidewit
--

ALTER TABLE ONLY public.readings ATTACH PARTITION public.readings_2024 FOR VALUES FROM ('2024-01-01') TO ('2025-01-01');


--
-- Name: orders id; Type: DEFAULT; Schema: public; Owner: sidewit
--

ALTER TABLE ONLY public.orders ALTER COLUMN id SET DEFAULT nextval('public.orders_id_seq'::regclass);


--
-- Data for Name: accounts; Type: TABLE DATA; Schema: auth; Owner: sidewit
--

COPY auth.accounts (id, email) FROM stdin;
\.


--
-- Data for Name: clicks; Type: TABLE DATA; Schema: public; Owner: sidewit
--

COPY public.clicks (id, kind, url) FROM stdin;
\.


--
-- Data for Name: events; Type: TABLE DATA; Schema: public; Owner: sidewit
--

COPY public.events (id, kind) FROM stdin;
1	a
\.


--
-- Data for Name: orders; Type: TABLE DATA; Schema: public; Owner: sidewit
--

COPY public.orders (id, user_id, created_by, status, channel, amount, tags, created_at) FROM stdin;
\.


--
-- Data for Name: orders_archive; Type: TABLE DATA; Schema: public; Owner: sidewit
--

COPY public.orders_archive (id, user_id, created_by, status, channel, amount, tags, created_at) FROM stdin;
\.


--
-- Data for Name: readings_2024; Type: TABLE DATA; Schema: public; Owner: sidewit
--

COPY public.readings_2024 (id, at, value) FROM stdin;
\.


--
-- Data for Name: users; Type: TABLE DATA; Schema: public; Owner: sidewit
--

COPY public.users (id, name, gender, mood, home, points) FROM stdin;
1	O'Reilly; DROP TABLE orders	\N	ok	\N	\N
2	tab\there	\N	ok	\N	\N
\.


--
-- Name: orders_id_seq; Type: SEQUENCE SET; Schema: public; Owner: sidewit
--

SELECT pg_catalog.setval('public.orders_id_seq', 1, false);


--
-- Name: users_id_seq; Type: SEQUENCE SET; Schema: public; Owner: sidewit
--

SELECT pg_catalog.setval('public.users_id_seq', 2, true);


--
-- Name: accounts accounts_pkey; Type: CONSTRAINT; Schema: auth; Owner: sidewit
--

ALTER TABLE ONLY auth.accounts
    ADD CONSTRAINT accounts_pkey PRIMARY KEY (id);


--
-- Name: orders_archive orders_archive_pkey; Type: CONSTRAINT; Schema: public; Owner: sidewit
--

ALTER TABLE ONLY public.orders_archive
    ADD CONSTRAINT orders_archive_pkey PRIMARY KEY (id);


--
-- Name: orders orders_pkey; Type: CONSTRAINT; Schema: public; Owner: sidewit
--

ALTER TABLE ONLY public.orders
    ADD CONSTRAINT orders_pkey PRIMARY KEY (id);


--
-- Name: readings readings_pkey; Type: CONSTRAINT; Schema: public; Owner: sidewit
--

ALTER TABLE ONLY public.readings
    ADD CONSTRAINT readings_pkey PRIMARY KEY (id, at);


--
-- Name: readings_2024 readings_2024_pkey; Type: CONSTRAINT; Schema: public; Owner: sidewit
--

ALTER TABLE ONLY public.readings_2024
    ADD CONSTRAINT readings_2024_pkey PRIMARY KEY (id, at);


--
-- Name: users users_pkey; Type: CONSTRAINT; Schema: public; Owner: sidewit
--

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_pkey PRIMARY KEY (id);


--
-- Name: orders_archive_lower_user_id_idx; Type: INDEX; Schema: public; Owner: sidewit
--

CREATE UNIQUE INDEX orders_archive_lower_user_id_idx ON public.orders_archive USING btree (lower((status)::text), user_id DESC NULLS LAST);


--
-- Name: orders_lower_user_id_idx; Type: INDEX; Schema: public; Owner: sidewit
--

CREATE UNIQUE INDEX orders_lower_user_id_idx ON public.orders USING btree (lower((status)::text), user_id DESC NULLS LAST);


--
-- Name: readings_at_idx; Type: INDEX; Schema: public; Owner: sidewit
--

CREATE INDEX readings_at_idx ON ONLY public.readings USING btree (at);


--
-- Name: readings_2024_at_idx; Type: INDEX; Schema: public; Owner: sidewit
--

CREATE INDEX readings_2024_at_idx ON public.readings_2024 USING btree (at);


--
-- Name: readings_2024_at_idx; Type: INDEX ATTACH; Schema: public; Owner: sidewit
--

ALTER INDEX public.readings_at_idx ATTACH PARTITION public.readings_2024_at_idx;


--
-- Name: readings_2024_pkey; Type: INDEX ATTACH; Schema: public; Owner: sidewit
--

ALTER INDEX public.readings_pkey ATTACH PARTITION public.readings_2024_pkey;


--
-- Name: orders touch; Type: TRIGGER; Schema: public; Owner: sidewit
--

CREATE TRIGGER touch BEFORE UPDATE ON public.orders FOR EACH ROW EXECUTE FUNCTION public.touch();


--
-- Name: orders orders_created_by_fkey; Type: FK CONSTRAINT; Schema: public; Owner: sidewit
--

ALTER TABLE ONLY public.orders
    ADD CONSTRAINT orders_created_by_fkey FOREIGN KEY (created_by) REFERENCES auth.accounts(id);


--
-- Name: orders orders_user_id_fkey; Type: FK CONSTRAINT; Schema: public; Owner: sidewit
--

ALTER TABLE ONLY public.orders
    ADD CONSTRAINT orders_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;


--
-- Name: orders; Type: ROW SECURITY; Schema: public; Owner: sidewit
--

ALTER TABLE public.orders ENABLE ROW LEVEL SECURITY;

--
-- Name: orders paid; Type: POLICY; Schema: public; Owner: sidewit
--

CREATE POLICY paid ON public.orders USING (((status)::text = 'PAID'::text));


--
-- PostgreSQL database dump complete
--

