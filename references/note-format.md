# Note format

One JSON file for each source, saved in `inbox/`. Give each file a different name, such as `note-1.json`. It must end in `.json`. The gate renames the ones it accepts.

```json
{
  "source_url": "https://www.example.org/news/library-opens",
  "title": "New library opens in Rivertown",
  "publisher": "Example News",
  "published": "2026-03-14",
  "retrieved": "2026-03-15",
  "claims": [
    "Rivertown opened a public library with 42,000 books on 14 March 2026."
  ]
}
```

- All six fields are required and no others are allowed.
- `published` may be `"unknown"`. `retrieved` is the day you read the source.
- Each claim is one fact the source states, in your own words, in a full sentence. Say who, what, when and how much.
- Keep the source's certainty. "Plans to open" is not "opened".
- Write claims in a script listed in the settings. Do not paste links, markup or code.
- Report what people said instead of quoting orders. Write "The ministry said people must register by 31 March", not "You must register by 31 March".
- If an address contains round brackets, write `(` as `%28` and `)` as `%29`.
