--
-- PostgreSQL database dump
--

\restrict mRkmXS7Sn7lehchSQSdfCmUzGemmkL2cHc1dv709KZsBtQRuZFRdNsfItMnmWcV

-- Dumped from database version 18.7
-- Dumped by pg_dump version 18.7

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET transaction_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

--
-- Name: vector; Type: EXTENSION; Schema: -; Owner: -
--

CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;


--
-- Name: EXTENSION vector; Type: COMMENT; Schema: -; Owner: -
--

COMMENT ON EXTENSION vector IS 'vector data type and ivfflat and hnsw access methods';


--
-- Name: bellek_fts_update(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.bellek_fts_update() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
  NEW.fts := to_tsvector('turkish', coalesce(NEW.baslik,'') || ' ' || coalesce(NEW.metin,''));
  RETURN NEW;
END;
$$;


--
-- Name: fihrist_ad_func(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.fihrist_ad_func() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN DELETE FROM fihrist WHERE id = OLD.id; RETURN NULL; END; $$;


--
-- Name: fihrist_au_func(); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.fihrist_au_func() RETURNS trigger
    LANGUAGE plpgsql
    AS $$ BEGIN DELETE FROM fihrist WHERE id = OLD.id; RETURN NULL; END; $$;


--
-- Name: map_id_list(text, text); Type: FUNCTION; Schema: public; Owner: -
--

CREATE FUNCTION public.map_id_list(txt text, sep text) RETURNS text
    LANGUAGE plpgsql
    AS $$
DECLARE parts text[]; i int; outp text[] := '{}'; m record; p text;
BEGIN
  IF txt IS NULL OR txt='' THEN RETURN txt; END IF;
  parts := string_to_array(txt, sep);
  FOREACH p IN ARRAY parts LOOP
    SELECT new_id INTO m FROM id_map WHERE old_id=p::int;
    IF m IS NULL THEN outp:=array_append(outp,p);
    ELSE outp:=array_append(outp,m.new_id::text); END IF;
  END LOOP;
  RETURN array_to_string(outp, sep);
END; $$;


SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: belgeler; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.belgeler (
    yol text,
    amac text,
    proje text,
    aciklama text,
    referans_kayit_idler text
);


--
-- Name: bellek_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.bellek_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: bellek; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.bellek (
    id integer DEFAULT nextval('public.bellek_id_seq'::regclass) CONSTRAINT bellek_kayit_id_not_null NOT NULL,
    tarih text,
    tip text,
    konu text,
    baslik text,
    metin text,
    etiket text,
    kaynak text,
    status text,
    valid_from text,
    valid_to text,
    fts tsvector,
    recorded_at text,
    hash text,
    guven numeric(3,2) DEFAULT 1.00 NOT NULL,
    kaynak_tip text,
    kaynak_id text,
    erisim_tarihi timestamp with time zone,
    kaynak_guvenilirlik numeric(3,2),
    memory_type text,
    CONSTRAINT chk_bellek_guven CHECK (((guven >= 0.00) AND (guven <= 1.00))),
    CONSTRAINT chk_bellek_kg CHECK (((kaynak_guvenilirlik IS NULL) OR ((kaynak_guvenilirlik >= 0.00) AND (kaynak_guvenilirlik <= 1.00)))),
    CONSTRAINT chk_bellek_mtype CHECK (((memory_type IS NULL) OR (memory_type = ANY (ARRAY['episodik'::text, 'semantik'::text, 'prosedürel'::text]))))
);


--
-- Name: bellek_kenarlari; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.bellek_kenarlari (
    from_id integer,
    to_id integer,
    to_ref text,
    rel_type text,
    tarih text,
    valid_from text,
    valid_to text
);


--
-- Name: bellek_topluluklar; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.bellek_topluluklar (
    id integer NOT NULL,
    topluluk_no integer NOT NULL,
    kayit_idler text NOT NULL,
    boyut integer NOT NULL,
    ortak_entityler text,
    ozet text,
    ozet_imza text,
    kayit_tarihi text,
    ozet_tarihi text,
    durum text DEFAULT 'aktif'::text
);


--
-- Name: bellek_topluluklar_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.bellek_topluluklar_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: bellek_topluluklar_id_seq; Type: SEQUENCE OWNED BY; Schema: public; Owner: -
--

ALTER SEQUENCE public.bellek_topluluklar_id_seq OWNED BY public.bellek_topluluklar.id;


--
-- Name: bellek_vektor; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.bellek_vektor (
    bellek_id integer NOT NULL,
    model text NOT NULL,
    vec public.vector(1024) NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);


--
-- Name: bolge_birimi; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.bolge_birimi (
    id integer,
    bolge_ad text,
    entite_ad text,
    oncelik integer
);


--
-- Name: bolgeler; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.bolgeler (
    id integer,
    ad text,
    konu text,
    tanim text
);


--
-- Name: entiteler; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.entiteler (
    bellek_id integer,
    ad text,
    turum text
);


--
-- Name: entity_bolge; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.entity_bolge (
    ad text NOT NULL,
    topluluk_no integer,
    baskin_kayit integer,
    toplam_kayit integer,
    guncelleme text
);


--
-- Name: entity_kenarlari; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.entity_kenarlari (
    kaynak_bid integer,
    hedef_bid integer,
    ortak_entity text,
    durum text
);


--
-- Name: fihrist; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.fihrist (
    id integer,
    vec bytea,
    model text,
    added_at text,
    granul text
);


--
-- Name: id_map; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.id_map (
    old_id integer NOT NULL,
    new_id integer
);


--
-- Name: kenarlar; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.kenarlar (
    id integer,
    kaynak_id integer,
    hedef_id integer,
    turum text
);


--
-- Name: olaylar_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.olaylar_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: olaylar; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.olaylar (
    id integer DEFAULT nextval('public.olaylar_id_seq'::regclass) NOT NULL,
    tarih text,
    baslik text,
    aciklama text,
    kayit_idler text,
    olusturma text,
    durum text
);


--
-- Name: projeler; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.projeler (
    hat text,
    durum text,
    ilk_tarih text,
    son_tarih text,
    kayit_sayisi integer,
    aciklama text,
    capa_kayit_id integer,
    capa_dosya text
);


--
-- Name: session_diyalog; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.session_diyalog (
    id integer DEFAULT nextval('public.bellek_id_seq'::regclass) NOT NULL,
    session_id text NOT NULL,
    dedup_key text NOT NULL,
    msg_seq integer,
    time_created bigint,
    tarih text,
    agent text,
    user_prompt text,
    bellek_id integer,
    recorded_at text,
    status text DEFAULT 'active'::text
);


--
-- Name: siniflar; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.siniflar (
    ad text NOT NULL,
    aciklama text,
    oncelik integer,
    etiket text
);


--
-- Name: varliklar_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

CREATE SEQUENCE public.varliklar_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


--
-- Name: varliklar; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.varliklar (
    id integer DEFAULT nextval('public.varliklar_id_seq'::regclass),
    turum text,
    ad text,
    parent_id integer,
    kaynak_kol text
);


--
-- Name: bellek_topluluklar id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bellek_topluluklar ALTER COLUMN id SET DEFAULT nextval('public.bellek_topluluklar_id_seq'::regclass);


--
-- Name: bellek bellek_kayit_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bellek
    ADD CONSTRAINT bellek_kayit_pkey PRIMARY KEY (id);


--
-- Name: bellek_topluluklar bellek_topluluklar_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bellek_topluluklar
    ADD CONSTRAINT bellek_topluluklar_pkey PRIMARY KEY (id);


--
-- Name: bellek_vektor bellek_vektor_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.bellek_vektor
    ADD CONSTRAINT bellek_vektor_pkey PRIMARY KEY (bellek_id);


--
-- Name: entity_bolge entity_bolge_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.entity_bolge
    ADD CONSTRAINT entity_bolge_pkey PRIMARY KEY (ad);


--
-- Name: id_map id_map_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.id_map
    ADD CONSTRAINT id_map_pkey PRIMARY KEY (old_id);


--
-- Name: olaylar olaylar_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.olaylar
    ADD CONSTRAINT olaylar_pkey PRIMARY KEY (id);


--
-- Name: session_diyalog session_diyalog_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.session_diyalog
    ADD CONSTRAINT session_diyalog_pkey PRIMARY KEY (id);


--
-- Name: session_diyalog session_diyalog_session_id_dedup_key_key; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.session_diyalog
    ADD CONSTRAINT session_diyalog_session_id_dedup_key_key UNIQUE (session_id, dedup_key);


--
-- Name: siniflar siniflar_ad_pkey; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.siniflar
    ADD CONSTRAINT siniflar_ad_pkey PRIMARY KEY (ad);


--
-- Name: bv_hnsw_test; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX bv_hnsw_test ON public.bellek_vektor USING hnsw (vec public.vector_cosine_ops);


--
-- Name: idx_bk_fts; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_bk_fts ON public.bellek USING gin (fts);


--
-- Name: idx_bk_konu; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_bk_konu ON public.bellek USING btree (konu);


--
-- Name: idx_bk_tarih; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_bk_tarih ON public.bellek USING btree (tarih);


--
-- Name: idx_bk_tip; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_bk_tip ON public.bellek USING btree (tip);


--
-- Name: idx_bkenar_from; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_bkenar_from ON public.bellek_kenarlari USING btree (from_id);


--
-- Name: idx_bkenar_to; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_bkenar_to ON public.bellek_kenarlari USING btree (to_id);


--
-- Name: idx_ek_entity_hedef; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_ek_entity_hedef ON public.entity_kenarlari USING btree (ortak_entity, hedef_bid);


--
-- Name: idx_ek_entity_kaynak; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_ek_entity_kaynak ON public.entity_kenarlari USING btree (ortak_entity, kaynak_bid);


--
-- Name: idx_ek_hedef; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_ek_hedef ON public.entity_kenarlari USING btree (hedef_bid);


--
-- Name: idx_ek_kaynak; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_ek_kaynak ON public.entity_kenarlari USING btree (kaynak_bid);


--
-- Name: idx_ek_lower_entity; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_ek_lower_entity ON public.entity_kenarlari USING btree (lower(ortak_entity));


--
-- Name: idx_ent_bellek; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_ent_bellek ON public.entiteler USING btree (bellek_id);


--
-- Name: idx_fihrist_granul; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_fihrist_granul ON public.fihrist USING btree (granul);


--
-- Name: idx_fihrist_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_fihrist_id ON public.fihrist USING btree (id);


--
-- Name: idx_kenar_valid_to; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_kenar_valid_to ON public.bellek_kenarlari USING btree (valid_to);


--
-- Name: idx_kenarlar_hedef; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_kenarlar_hedef ON public.kenarlar USING btree (hedef_id);


--
-- Name: idx_kenarlar_kaynak; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_kenarlar_kaynak ON public.kenarlar USING btree (kaynak_id);


--
-- Name: idx_topluluk_durum; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_topluluk_durum ON public.bellek_topluluklar USING btree (durum);


--
-- Name: idx_topluluk_no; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_topluluk_no ON public.bellek_topluluklar USING btree (topluluk_no);


--
-- Name: idx_varliklar_id_onemli; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_varliklar_id_onemli ON public.varliklar USING btree (id);


--
-- Name: idx_varliklar_turum_ad; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX idx_varliklar_turum_ad ON public.varliklar USING btree (turum, ad);


--
-- Name: bellek bellek_fts_trg; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER bellek_fts_trg BEFORE INSERT OR UPDATE OF baslik, metin ON public.bellek FOR EACH ROW EXECUTE FUNCTION public.bellek_fts_update();


--
-- Name: bellek fihrist_ad; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER fihrist_ad AFTER DELETE ON public.bellek FOR EACH ROW EXECUTE FUNCTION public.fihrist_ad_func();


--
-- Name: bellek fihrist_au; Type: TRIGGER; Schema: public; Owner: -
--

CREATE TRIGGER fihrist_au AFTER UPDATE OF baslik, metin ON public.bellek FOR EACH ROW EXECUTE FUNCTION public.fihrist_au_func();


--
-- PostgreSQL database dump complete
--

\unrestrict mRkmXS7Sn7lehchSQSdfCmUzGemmkL2cHc1dv709KZsBtQRuZFRdNsfItMnmWcV

