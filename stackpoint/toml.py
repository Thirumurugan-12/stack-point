"""Just enough TOML for stack.toml: sections, arrays of tables, and scalars.

The standard library's tomllib arrived in Python 3.11, and the CLI should run
on 3.10 too, so this reads the shape stack.toml actually uses and nothing more.
"""
_TRUE = ('true', 'false')


def _value(text):
    text = text.strip()
    if text.startswith('[') and text.endswith(']'):
        inner = text[1:-1].strip()
        return [_value(x) for x in inner.split(',')] if inner else []
    if text.startswith('"') and text.endswith('"'):
        return text[1:-1]
    if text in _TRUE:
        return text == 'true'
    try:
        return int(text)
    except ValueError:
        return text


def loads(text):
    out = {}
    table = out
    for line in text.splitlines():
        line = line.split('#', 1)[0].strip()
        if not line:
            continue
        if line.startswith('[[') and line.endswith(']]'):
            name = line[2:-2].strip()
            table = {}
            out.setdefault(name, []).append(table)
        elif line.startswith('[') and line.endswith(']'):
            table = out.setdefault(line[1:-1].strip(), {})
        else:
            key, _, val = line.partition('=')
            table[key.strip()] = _value(val)
    return out


def load(path):
    return loads(open(path).read())
