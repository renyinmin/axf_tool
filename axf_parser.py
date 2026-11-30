import re
from collections import defaultdict
from dataclasses import dataclass
from itertools import islice

from elftools.dwarf.dwarf_expr import DWARFExprParser
from elftools.elf.elffile import ELFFile


_NAME = re.compile(r'[A-Za-z_$][\w$]*')
_STEP = re.compile(r'\.([A-Za-z_$][\w$]*)|\[([0-9]+)\]')
_QUALIFIERS = {'DW_TAG_typedef', 'DW_TAG_const_type', 'DW_TAG_volatile_type', 'DW_TAG_restrict_type'}
_RECORDS = {'DW_TAG_structure_type', 'DW_TAG_union_type', 'DW_TAG_class_type'}


@dataclass(frozen=True)
class Variable:
    address: int
    display_type: str | None
    expandable: bool = False


class AXFParser:
    def __init__(self, axf_path: str):
        self.symbols = {}
        self._addresses = defaultdict(set)
        self._variables = defaultdict(list)
        self._members = {}
        self._arrays = {}
        with open(axf_path, 'rb') as stream:
            elf = ELFFile(stream)
            for section in elf.iter_sections():
                if section.header['sh_type'] not in ('SHT_SYMTAB', 'SHT_DYNSYM'):
                    continue
                for symbol in section.iter_symbols():
                    if (symbol.name and symbol['st_info']['type'] == 'STT_OBJECT'
                            and symbol['st_shndx'] not in ('SHN_UNDEF', 'SHN_COMMON')):
                        self._addresses[symbol.name].add(symbol['st_value'])
                        self.symbols[symbol.name] = symbol['st_value']
            self._names = sorted(self.symbols, key=str.casefold)
            if elf.has_dwarf_info(strict=True):
                dwarf = elf.get_dwarf_info()
                for cu in dwarf.iter_CUs():
                    for die in cu.iter_DIEs():
                        if die.tag != 'DW_TAG_variable' or self._constant(die, 'DW_AT_declaration'):
                            continue
                        location = die.attributes.get('DW_AT_location')
                        if location is None:
                            continue
                        declaration = die
                        if 'DW_AT_specification' in die.attributes:
                            declaration = die.get_DIE_from_attribute('DW_AT_specification')
                        attr = die.attributes.get('DW_AT_name') or declaration.attributes.get('DW_AT_name')
                        if attr:
                            name = attr.value.decode(errors='replace')
                            if name in self.symbols:
                                self._variables[name].append((die, declaration))

    @staticmethod
    def _constant(die, name):
        attr = die.attributes.get(name)
        if attr is not None and isinstance(attr.value, (int, bool)) and not attr.form.startswith('DW_FORM_ref'):
            return attr.value
        return None

    @staticmethod
    def _type(die):
        seen = set()
        while die is not None and 'DW_AT_type' in die.attributes and die.offset not in seen:
            seen.add(die.offset)
            die = die.get_DIE_from_attribute('DW_AT_type')
            if die.tag not in _QUALIFIERS:
                return die
        return None

    @staticmethod
    def _expression(die, name):
        attr = die.attributes.get(name)
        if attr is not None and isinstance(attr.value, (bytes, list, tuple)):
            return DWARFExprParser(die.cu.structs).parse_expr(attr.value)
        return []

    def _root(self, name):
        addresses = self._addresses.get(name)
        if not addresses:
            raise ValueError(f'变量不存在：{name}')
        if len(addresses) != 1:
            raise ValueError(f'变量名对应多个地址：{name}')
        address = next(iter(addresses))
        for die, declaration in self._variables.get(name, ()):
            ops = self._expression(die, 'DW_AT_location')
            if len(ops) != 1:
                continue
            op = ops[0]
            if op.op_name == 'DW_OP_addr':
                location = op.args[0]
            elif op.op_name in ('DW_OP_addrx', 'DW_OP_GNU_addr_index'):
                location = die.cu.dwarfinfo.get_addr(die.cu, op.args[0])
            else:
                continue
            if location == address:
                typed_die = die if 'DW_AT_type' in die.attributes else declaration
                return address, self._type(typed_die)
        return address, None

    def _record_members(self, die):
        if die.offset not in self._members:
            members = {}
            for child in die.iter_children():
                name = child.attributes.get('DW_AT_name')
                if child.tag == 'DW_TAG_member' and name is not None:
                    members[name.value.decode(errors='replace')] = child
            self._members[die.offset] = members
        return self._members[die.offset]

    def _member_offset(self, record, member):
        if any(key in member.attributes for key in ('DW_AT_bit_size', 'DW_AT_bit_offset', 'DW_AT_data_bit_offset')):
            raise ValueError('暂不支持位域')
        offset = self._constant(member, 'DW_AT_data_member_location')
        if offset is not None:
            return offset
        ops = self._expression(member, 'DW_AT_data_member_location')
        if len(ops) == 1 and ops[0].op_name == 'DW_OP_plus_uconst':
            return ops[0].args[0]
        if len(ops) == 2 and ops[0].op_name == 'DW_OP_constu' and ops[1].op_name == 'DW_OP_plus':
            return ops[0].args[0]
        if record.tag == 'DW_TAG_union_type' and 'DW_AT_data_member_location' not in member.attributes:
            return 0
        raise ValueError('无法解析成员偏移')

    def _array(self, die):
        if die.offset in self._arrays:
            return self._arrays[die.offset]
        if (self._constant(die, 'DW_AT_ordering') not in (None, 0)
                or any(key in die.attributes for key in ('DW_AT_byte_stride', 'DW_AT_bit_stride'))):
            raise ValueError('暂不支持此数组布局')
        bounds = []
        for child in die.iter_children():
            if child.tag != 'DW_TAG_subrange_type':
                continue
            lower = self._constant(child, 'DW_AT_lower_bound')
            count = self._constant(child, 'DW_AT_count')
            upper = self._constant(child, 'DW_AT_upper_bound')
            if (lower not in (None, 0) or ('DW_AT_lower_bound' in child.attributes and lower is None)
                    or any(key in child.attributes for key in ('DW_AT_byte_stride', 'DW_AT_bit_stride'))):
                raise ValueError('暂不支持此数组布局')
            if count is None and upper is not None:
                count = upper + 1
            if count is None or count < 0:
                raise ValueError('缺少数组长度信息')
            bounds.append(count)
        if not bounds:
            raise ValueError('缺少数组维度信息')
        element = self._type(die)
        width = self._byte_size(element)
        strides = []
        for count in reversed(bounds):
            strides.append(width)
            width *= count
        layout = element, tuple(zip(bounds, reversed(strides))), width
        self._arrays[die.offset] = layout
        return layout

    def _byte_size(self, die):
        if die is not None:
            size = self._constant(die, 'DW_AT_byte_size')
            if size is not None and size > 0:
                return size
            if die.tag == 'DW_TAG_array_type':
                return self._array(die)[2]
        raise ValueError('缺少元素字节大小')

    def _locate(self, path):
        root = _NAME.match(path)
        if root is None:
            raise ValueError('请输入变量路径')
        address, die = self._root(root[0])
        pos = root.end()
        dimension = 0
        while pos < len(path):
            step = _STEP.match(path, pos)
            if not step:
                raise ValueError('变量路径尚未完成或格式错误')
            if die is None:
                raise ValueError('缺少 DWARF 类型信息')
            member_name, index_text = step.groups()
            if member_name is not None:
                if die.tag not in _RECORDS:
                    raise ValueError('该路径需要先指定数组下标，或当前类型没有成员')
                member = self._record_members(die).get(member_name)
                if member is None:
                    raise ValueError(f'成员不存在：{member_name}')
                address += self._member_offset(die, member)
                die = self._type(member)
            else:
                if die.tag != 'DW_TAG_array_type':
                    raise ValueError('当前类型不是数组')
                element, dimensions, _ = self._array(die)
                count, stride = dimensions[dimension]
                index = int(index_text)
                if index >= count:
                    raise ValueError(f'数组下标越界：{index}，数组长度 {count}')
                address += index * stride
                dimension += 1
                if dimension == len(dimensions):
                    die, dimension = element, 0
            pos = step.end()
        return address, die, dimension

    def resolve_variable(self, path):
        address, die, _ = self._locate(path.strip())
        if die is None:
            return Variable(address, None)
        if die.tag in _RECORDS or die.tag == 'DW_TAG_array_type':
            return Variable(address, None, expandable=True)
        if die.tag == 'DW_TAG_enumeration_type' and 'DW_AT_type' in die.attributes:
            die = self._type(die) or die
        size = self._constant(die, 'DW_AT_byte_size')
        encoding = self._constant(die, 'DW_AT_encoding')
        if size == 4 and encoding == 4:
            return Variable(address, 'float')
        if size in (1, 2, 4) and encoding in (2, 5, 6, 7, 8):
            prefix = 'int' if encoding in (5, 6) else 'uint'
            return Variable(address, f'{prefix}{size * 8}')
        return Variable(address, None)

    def complete(self, text, limit=30):
        text = text.strip()
        if not text or limit <= 0:
            return []
        if not any(sep in text for sep in '.['):
            return self._match(self._names, text, limit)
        split = max(text.rfind('.'), text.rfind('['))
        parent, separator, query = text[:split], text[split], text[split + 1:]
        try:
            _, die, dimension = self._locate(parent)
            if die is None:
                return []
            if separator == '.' and die.tag in _RECORDS:
                return [f'{parent}.{name}' for name in self._match(self._record_members(die), query, limit)]
            if separator == '[' and die.tag == 'DW_TAG_array_type':
                _, dimensions, _ = self._array(die)
                count, _ = dimensions[dimension]
                return [f'{parent}[{index}]' for index in islice(self._indices(query, count), limit)]
        except ValueError:
            pass
        return []

    @staticmethod
    def _match(names, query, limit):
        prefix, contains = [], []
        query = query.casefold()
        for name in names:
            folded = name.casefold()
            if folded.startswith(query):
                prefix.append(name)
                if len(prefix) == limit:
                    break
            elif query in folded and len(contains) < limit:
                contains.append(name)
        return (prefix + contains)[:limit]

    @staticmethod
    def _indices(query, count):
        if not query:
            yield from range(count)
        elif re.fullmatch(r'[0-9]+', query) and len(query) <= len(str(count)):
            first = int(query)
            if first < count:
                yield first
            if first and not query.startswith('0'):
                start, stop = first * 10, (first + 1) * 10
                while start < count:
                    yield from range(start, min(stop, count))
                    start, stop = start * 10, stop * 10

    def get_variable_address(self, variable_path: str):
        try:
            return self.resolve_variable(variable_path).address
        except ValueError:
            return None

    def list_global_variables(self):
        return self.symbols

    def infer_variable_type(self, variable_path: str):
        try:
            return self.resolve_variable(variable_path).display_type or 'hex'
        except ValueError:
            return 'hex'
