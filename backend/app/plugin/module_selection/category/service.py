import csv
import hashlib
import io
import json
import unicodedata
from datetime import UTC, datetime

from pydantic import ValidationError
from sqlalchemy import select

from app.core.exceptions import CustomException

from .crud import CategoryCRUD
from .model import CategoryModel
from .schema import CategoryFields, CategoryImportRow

MAX_DEPTH = 12
MAX_IMPORT_ROWS = 2000
FIELDS = ("code", "name", "parent_code", "sort_order", "status", "search_keyword", "search_keywords", "source", "external_id")


def invalid(message, status=400):
    return CustomException(msg=message, status_code=status)


def name_key(name):
    return unicodedata.normalize("NFKC", name).strip().casefold()


def catalog(rows):
    """以稳定编码验证整棵树，也用于导入预览。"""
    by_id = {row.id: row.code for row in rows}
    return {row.code: {
        "id": row.id, "code": row.code, "name": row.name,
        "parent_code": by_id.get(row.parent_id), "sort_order": row.sort_order,
        "status": row.status, "search_keyword": row.search_keyword, "source": row.source,
        "search_keywords": row.search_keywords,
        "external_id": row.external_id,
    } for row in rows if not row.is_deleted}


def paths_for(nodes):
    paths, visiting, siblings = {}, set(), set()
    for node in nodes.values():
        sibling = (node["parent_code"], name_key(node["name"]))
        if sibling in siblings:
            raise invalid("同一父类目下名称重复，根类目也不能重名")
        siblings.add(sibling)

    def visit(code, depth=1):
        if depth > MAX_DEPTH:
            raise invalid(f"类目层级最多 {MAX_DEPTH} 层")
        if code in visiting:
            raise invalid("父级关系形成循环，不能把类目移到自己或后代下面")
        if code in paths:
            return paths[code]
        node = nodes.get(code)
        if node is None:
            raise invalid(f"父类目不存在：{code}")
        visiting.add(code)
        parent = visit(node["parent_code"], depth + 1) if node["parent_code"] else []
        result = parent + [node]
        if len(result) > MAX_DEPTH:
            raise invalid(f"类目层级最多 {MAX_DEPTH} 层")
        visiting.remove(code)
        paths[code] = result
        return result
    for code in nodes:
        visit(code)
    return paths


class CategoryService:
    def __init__(self, auth, db):
        self.auth, self.db = auth, db
        self.crud = CategoryCRUD(db)

    async def tree(self):
        nodes = catalog(await self.crud.rows())
        paths = paths_for(nodes)
        output = {}
        for code, node in nodes.items():
            output[code] = {**node, "children": [], "path_names": [p["name"] for p in paths[code]],
                            "selectable": all(p["status"] == 0 for p in paths[code])}
        roots = []
        for code in sorted(nodes, key=lambda key: (nodes[key]["sort_order"], nodes[key]["id"])):
            parent = nodes[code]["parent_code"]
            (output[parent]["children"] if parent else roots).append(output[code])
        return roots

    async def resolve(self, category_id):
        await self.crud.lock()
        rows = await self.crud.rows(lock=True)
        nodes = catalog(rows)
        node = next((node for node in nodes.values() if node["id"] == category_id), None)
        if node is None:
            raise invalid("请选择已建立的有效类目", 409)
        path = paths_for(nodes)[node["code"]]
        if any(p["status"] != 0 for p in path):
            raise invalid("所选类目或其上级已停用，请选择启用的类目", 409)
        return node, [{key: item[key] for key in ("id", "code", "name")} for item in path]

    async def save(self, data: CategoryFields, category_id=None):
        await self.crud.lock()
        rows = await self.crud.rows(lock=True)
        by_id = {row.id: row for row in rows if not row.is_deleted}
        row = by_id.get(category_id) if category_id else None
        if category_id and row is None:
            raise invalid("类目不存在", 404)
        parent = by_id.get(data.parent_id) if data.parent_id else None
        if data.parent_id and parent is None:
            raise invalid("父类目不存在")
        code = row.code if row else data.code
        if row is None and any(existing.code == code for existing in rows):
            raise invalid("类目编码已使用，含历史已删除编码，请使用其他编码", 409)
        nodes = catalog(rows)
        nodes[code] = {"id": row.id if row else None, "code": code,
                       **data.model_dump(exclude={"code", "parent_id"}), "parent_code": parent.code if parent else None}
        paths_for(nodes)
        if row is None:
            row = CategoryModel(code=code, created_id=self.auth.user.id)
            self.db.add(row)
        self.assign(row, nodes[code], data.parent_id)
        await self.db.flush()
        return {"id": row.id, "code": row.code}

    def assign(self, row, node, parent_id):
        for key in ("name", "sort_order", "status", "search_keyword", "search_keywords", "source", "external_id"):
            setattr(row, key, node[key])
        row.parent_id = parent_id
        row.sibling_key = hashlib.sha256(f"{parent_id or 0}:{name_key(row.name)}".encode()).hexdigest()
        row.updated_id = self.auth.user.id

    async def delete(self, category_id):
        from app.plugin.module_selection.research.model import ResearchTaskModel

        await self.crud.lock()
        rows = await self.crud.rows(lock=True)
        row = next((r for r in rows if r.id == category_id and not r.is_deleted), None)
        if row is None:
            raise invalid("类目不存在", 404)
        if any(r.parent_id == category_id and not r.is_deleted for r in rows):
            raise invalid("存在子类目，请先处理子类目，或停用此类目", 409)
        if await self.db.scalar(select(ResearchTaskModel.id).where(ResearchTaskModel.category_id == category_id).limit(1)):
            raise invalid("已有研究任务引用此类目，请使用停用以保留关联", 409)
        row.is_deleted, row.deleted_id, row.deleted_time = True, self.auth.user.id, datetime.now(UTC)
        row.sibling_key = f"deleted:{row.uuid}"
        await self.db.flush()

    def import_plan(self, rows, text):
        reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff"), newline=""), strict=True)
        headers = reader.fieldnames or []
        if len(set(headers)) != len(headers) or not {"code", "name"} <= set(headers) or set(headers) - set(FIELDS):
            raise invalid("CSV 表头必须含 code、name，仅支持模板列，且不能重名")
        nodes = catalog(rows)
        seen, changes = set(), []
        reserved = {row.code for row in rows if row.is_deleted}
        try:
            for line, raw in enumerate(reader, 2):
                if line > MAX_IMPORT_ROWS + 1:
                    raise invalid(f"每次最多导入 {MAX_IMPORT_ROWS} 行类目")
                if None in raw or any(value is None for value in raw.values()):
                    raise invalid(f"CSV 第 {line} 行列数不匹配")
                values = {key: value.strip() for key, value in raw.items()}
                if "search_keywords" in values:
                    values["search_keywords"] = json.loads(values["search_keywords"]) if values["search_keywords"] else []
                for key in ("sort_order", "status"):
                    if key in values:
                        values[key] = int(values[key] or "0")
                for key in ("parent_code", "search_keyword", "external_id"):
                    if key in values and not values[key]:
                        values[key] = None
                if values.get("parent_code"):
                    values["parent_code"] = values["parent_code"].lower()
                item = CategoryImportRow.model_validate(values)
                if item.code in seen or item.code in reserved:
                    raise invalid(f"CSV 第 {line} 行编码重复或已被历史类目使用：{item.code}")
                seen.add(item.code)
                prior = nodes.get(item.code)
                supplied = item.model_dump(exclude_unset=True, exclude={"parent_id"})
                defaults = item.model_dump(exclude={"parent_id"})
                nodes[item.code] = {**(prior or defaults), **supplied, "id": prior["id"] if prior else None}
                changes.append({"code": item.code, "action": "update" if prior else "create"})
        except (ValueError, ValidationError, csv.Error) as error:
            raise invalid(f"CSV 第 {reader.line_num} 行格式不正确：{str(error)[:240]}") from error
        if not changes:
            raise invalid("CSV 没有类目数据")
        paths = paths_for(nodes)
        for change in changes:
            node = nodes[change["code"]]
            change.update(name=node["name"], parent_code=node["parent_code"],
                          path_names=[p["name"] for p in paths[change["code"]]],
                          **{key: node[key] for key in ("status", "search_keyword", "search_keywords", "source", "external_id")})
        state = [{"id": row.id, "code": row.code, "deleted": row.is_deleted, "sibling_key": row.sibling_key,
                  **({} if row.is_deleted else catalog([row]).get(row.code, {})), "parent_id": row.parent_id} for row in rows]
        signature = hashlib.sha256(json.dumps({"state": state, "csv": text}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        return nodes, changes, signature

    async def preview(self, text):
        _, changes, signature = self.import_plan(await self.crud.rows(), text)
        return {"preview_hash": signature, "rows": changes,
                "created": sum(row["action"] == "create" for row in changes),
                "updated": sum(row["action"] == "update" for row in changes)}

    async def apply_import(self, text, preview_hash):
        await self.crud.lock()
        rows = await self.crud.rows(lock=True)
        nodes, changes, signature = self.import_plan(rows, text)
        if signature != preview_hash:
            raise invalid("类目或导入内容已变化，请重新预览后确认", 409)
        existing = {row.code: row for row in rows if not row.is_deleted}
        # 暂存唯一键，使同批交换同级名称或移动节点不会误撞原有键。
        for change in changes:
            row = existing.get(change["code"])
            if row:
                row.sibling_key = f"importing:{row.uuid}"
        await self.db.flush()
        paths = paths_for(nodes)
        for change in sorted(changes, key=lambda item: len(paths[item["code"]])):
            code = change["code"]
            node = nodes[code]
            row = existing.get(code)
            if row is None:
                row = CategoryModel(code=code, created_id=self.auth.user.id)
                self.db.add(row)
                existing[code] = row
            parent = existing.get(node["parent_code"]) if node["parent_code"] else None
            self.assign(row, node, parent.id if parent else None)
            await self.db.flush()
        return {"created": sum(c["action"] == "create" for c in changes),
                "updated": sum(c["action"] == "update" for c in changes)}
