-- The schema pg_dump wrote to shop_pg_dump.sql: importing either must give the same Context.
CREATE SCHEMA auth;
CREATE TYPE public.mood AS ENUM ('ok', 'it''s; fine', '슬픔');
CREATE TYPE public.address AS (street text, zip text);
CREATE DOMAIN public.score AS integer CHECK (VALUE >= 0);

CREATE TABLE auth.accounts (id uuid PRIMARY KEY, email text);

CREATE TABLE public.users (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name varchar(50) NOT NULL,
    gender char(1) CHECK (gender IN ('F', 'M')),
    mood public.mood DEFAULT 'ok',
    home public.address,
    points public.score
);

CREATE TABLE public.orders (
    id bigserial PRIMARY KEY,
    user_id bigint NOT NULL REFERENCES public.users (id) ON DELETE CASCADE,
    created_by uuid REFERENCES auth.accounts (id),
    status varchar(20) NOT NULL CHECK (status IN ('PAID', 'SENT')),
    channel text CHECK (channel IS NULL OR channel IN ('web', 'app')),
    amount numeric(12, 2) CHECK (amount > 0),
    tax numeric GENERATED ALWAYS AS (amount * 0.1) STORED,
    tags text[] DEFAULT '{}',
    created_at timestamptz DEFAULT now(),
    CONSTRAINT short_status CHECK (status IN ('PAID', 'SENT') AND length(status) < 5)
) WITH (fillfactor = 70);
CREATE UNIQUE INDEX ON public.orders (lower(status), user_id DESC NULLS LAST);
COMMENT ON TABLE public.orders IS 'orders; "all" of them
\d+ is not a psql command here';
COMMENT ON CONSTRAINT short_status ON public.orders IS 'x';
ALTER TABLE public.orders ENABLE ROW LEVEL SECURITY;
CREATE POLICY paid ON public.orders USING (status = 'PAID');

CREATE TABLE public.readings (id bigint, at date, value numeric, PRIMARY KEY (id, at))
    PARTITION BY RANGE (at);
CREATE TABLE public.readings_2024 PARTITION OF public.readings
    FOR VALUES FROM ('2024-01-01') TO ('2025-01-01');
CREATE INDEX ON public.readings (at);

CREATE TABLE public.events (id bigint NOT NULL, kind text CHECK (kind IN ('a', 'b')));
CREATE TABLE public.clicks (url text) INHERITS (public.events);
CREATE TABLE public.orders_archive (LIKE public.orders INCLUDING ALL);

CREATE VIEW public.paid_orders AS SELECT id FROM public.orders WHERE status = 'PAID';
CREATE FUNCTION public.touch() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.created_at := now(); -- a comment with a ' in it
    RETURN NEW;
END;
$$;
CREATE TRIGGER touch BEFORE UPDATE ON public.orders
    FOR EACH ROW EXECUTE FUNCTION public.touch();
CREATE FUNCTION public.next(x int) RETURNS int LANGUAGE sql
    BEGIN ATOMIC SELECT CASE WHEN x > 0 THEN x + 1 END; SELECT x + 2; END;

INSERT INTO public.users (name) VALUES ('O''Reilly; DROP TABLE orders'), (E'tab\there');
INSERT INTO public.events VALUES (1, 'a');
