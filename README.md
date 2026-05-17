# PrivyPDF Redactor

PrivyPDF Redactor is a user-friendly desktop and console tool for hiding sensitive
values in PDF form responses. It creates protected copies and keeps original PDFs unchanged.

It applies real PDF redactions: covered text is removed from the file and replaced
with black boxes.

Licensed under the Apache License, Version 2.0. See `LICENSE` and `NOTICE`.

## Install

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

Initialize folders and rules:

```bash
.venv/bin/python privypdf_redactor.py --init
```

This creates:

- `input/` - put source PDFs here
- `output/` - redacted copies are written here with the same file names
- `privypdf_rules.json` - editable field rules

## Desktop App

```bash
.venv/bin/python privypdf_desktop.py
```

or:

```bash
.venv/bin/python privypdf_redactor.py --gui
```

The desktop command starts a local app in your browser and prints a
`http://127.0.0.1:...` link. It runs locally on your machine; attached PDFs are
processed in a local temporary workspace.

Typical workflow:

1. Choose an input PDF or folder.
2. Choose an output folder.
3. Select checkboxes such as `Names`, `Email addresses`, or `Age`.
4. Optionally add your own field labels.
5. Click `Hide in PDFs`.

The default selection hides names and email addresses.

The browser-style desktop app also supports direct PDF attachments. Attach one or
more files, click `Hide in PDFs`, then download the processed PDF copies from
the results area.

## Console App

Interactive console:

```bash
.venv/bin/python privypdf_redactor.py
```

Batch process `input/` to `output/`:

```bash
.venv/bin/python privypdf_redactor.py --batch
```

Process one PDF or folder:

```bash
.venv/bin/python privypdf_redactor.py "/path/to/file-or-folder" -o output
```

Choose fields:

```bash
.venv/bin/python privypdf_redactor.py input --hide name,email
.venv/bin/python privypdf_redactor.py input --hide name,age
.venv/bin/python privypdf_redactor.py input --hide all
```

Preview without writing PDFs:

```bash
.venv/bin/python privypdf_redactor.py input --dry-run
```

List configured fields:

```bash
.venv/bin/python privypdf_redactor.py --list-fields
```

Add a new field from the console:

```bash
.venv/bin/python privypdf_redactor.py --add-field "Student IDs" --field-label "Student ID,Participant ID"
```

Hide exact extra values anywhere in a PDF:

```bash
.venv/bin/python privypdf_redactor.py input --custom-value "Jane Doe,jane@example.com"
```

By default email redaction targets email answers after email labels, so consent-form
contact emails are not hidden accidentally. To hide every email address anywhere:

```bash
.venv/bin/python privypdf_redactor.py input --all-emails
```

## Built-In Fields

- `name` - full name, first name, second name, surname, family name, signature fields
- `email` - email answers
- `phone`
- `age`
- `address`
- `demographics`

## Add New Fields Manually

You can also edit `privypdf_rules.json`:

```json
{
  "categories": {
    "student_id": {
      "title": "Student IDs",
      "enabled_by_default": false,
      "validator": "free_text",
      "labels": ["Student ID", "Participant ID"]
    }
  }
}
```

Available validators:

- `name`
- `email`
- `phone`
- `age`
- `free_text`
