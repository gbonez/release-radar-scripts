-- Reference schema (already present in the Railway database). Safe to re-run locally.
CREATE TABLE IF NOT EXISTS songs_played_data (id SERIAL PRIMARY KEY, spotify_id VARCHAR NOT NULL, name VARCHAR NOT NULL, artist VARCHAR NOT NULL, artist_id VARCHAR, artists JSON, isrc VARCHAR, album VARCHAR, album_image_url VARCHAR, spotify_url VARCHAR, duration_ms INTEGER, genres_by_source JSON NOT NULL, genres_checked_at TIMESTAMP WITHOUT TIME ZONE, updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL);
CREATE INDEX IF NOT EXISTS ix_songs_played_data_artist ON songs_played_data (artist);
CREATE INDEX IF NOT EXISTS ix_songs_played_data_isrc ON songs_played_data (isrc);
CREATE UNIQUE INDEX IF NOT EXISTS ix_songs_played_data_spotify_id ON songs_played_data (spotify_id);
CREATE TABLE IF NOT EXISTS played_data (id SERIAL PRIMARY KEY, song_id INTEGER NOT NULL REFERENCES songs_played_data (id), played_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, CONSTRAINT uq_played_song_time UNIQUE (song_id, played_at));
CREATE INDEX IF NOT EXISTS ix_played_data_played_at ON played_data (played_at);
CREATE INDEX IF NOT EXISTS ix_played_data_song_id ON played_data (song_id);
CREATE TABLE IF NOT EXISTS music_genres (id SERIAL PRIMARY KEY, song_id INTEGER NOT NULL REFERENCES songs_played_data (id), source VARCHAR NOT NULL, name VARCHAR NOT NULL, CONSTRAINT uq_music_genre UNIQUE (song_id, source, name));
CREATE INDEX IF NOT EXISTS ix_music_genres_name ON music_genres (name);
CREATE INDEX IF NOT EXISTS ix_music_genres_song_id ON music_genres (song_id);
CREATE TABLE IF NOT EXISTS music_spotify_auth (id SERIAL PRIMARY KEY, refresh_token VARCHAR NOT NULL, updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL);
