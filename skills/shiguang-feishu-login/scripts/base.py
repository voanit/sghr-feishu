"""直接调用本人飞书CLI办理招聘；数据在Base，本机仅保留私有操作凭证。"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

VIEWS = {
    'applications': ('应聘记录', ['应聘编号','候选人','岗位','招聘负责人','阶段','流程状态','当前简历','最近跟进','下次跟进时间'], '可访问人员'),
    'candidates': ('候选人', ['候选人编号','姓名','城市','技能','状态'], '可访问人员'),
    'interviews': ('面试记录', ['面试编号','关联应聘','轮次','面试方式','开始时间','结束时间','时区','面试官','状态','评价','结果','日程状态','外部日程引用'], None),
    'offers': ('Offer', ['Offer编号','关联应聘','类型','入职日期','工作地点','审核状态','发送状态','候选人回应'], None),
    'positions': ('岗位库', ['岗位编号','标准名称','岗位职责','状态','核实状态','负责人'], None),
    'tasks': ('招聘待办', ['任务编号','任务标题','任务类型','状态','处理人','关联应聘','截止时间','处理结果','结果说明','任务版本'], '处理人'),
    'mailboxes': ('邮箱连接', ['邮箱地址','用途','飞书所有人','允许代理人员','迁入启用','连接状态','凭据引用','收件文件夹','发件人筛选','拉取起始日期','自动拉取设置'], None),
    'templates': ('邮件模板', ['模板名称','用途编码','版本','发布状态','可发送','实际发送主题','允许变量','必填变量'], None),
    'demands': ('招聘需求', ['需求编号','关联岗位','部门','城市','计划人数','招聘负责人','状态','约面负责人','默认面试官'], None),
}
TASK_FIELDS = ['任务编号','任务标题','任务类型','状态','处理人','关联应聘','处理结果','结果说明','任务版本','完成时间']
RESULTS = {'简历初筛':['进入约面','暂缓','不进入面试'], '约面联系':['已联系','候选人放弃'], '面试反馈':['已提交反馈'], '归岗确认':['已确认归岗']}
ROLES = {'招聘助理','招聘专员','招聘负责人','招聘管理员','面试官','管理层查看'}
HR = {'招聘助理','招聘专员','招聘负责人','招聘管理员'}
ROLE_VIEWS = {
    '招聘管理员':list(VIEWS), '招聘负责人':list(VIEWS),
    '招聘专员':['tasks','applications','candidates','interviews','offers','positions','demands','mailboxes'],
    '招聘助理':['tasks','applications','candidates','interviews','positions','demands'],
    '面试官':['tasks','interviews'],
    '管理层查看':['applications','candidates','interviews','offers','positions','demands'],
}

class RecruitError(RuntimeError):
    pass

class AccessDenied(RecruitError):
    pass

def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()

def ids(value):
    return {p['id'] for p in value or [] if isinstance(p,dict) and isinstance(p.get('id'),str)}

def option(value):
    if not isinstance(value,list) or len(value)!=1 or not isinstance(value[0],str):
        raise RecruitError('单选字段未按当前CLI契约返回，请核对真实字段')
    return value[0]

def private_json(file, value, exclusive=False):
    file.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    if file.is_symlink(): raise RecruitError('操作凭证不能是符号链接')
    flags=os.O_WRONLY|os.O_CREAT|(os.O_EXCL if exclusive else os.O_TRUNC)
    with os.fdopen(os.open(file,flags,0o600),'w') as out:
        json.dump(value,out,ensure_ascii=False,indent=2); out.flush(); os.fsync(out.fileno())

def auth_status(cli, verify=False, profile=None, expected_app_id=None):
    # 招聘调用固定命名配置，禁止静默借用其他Agent的默认应用。
    if not profile: raise RecruitError('请先配置招聘专用飞书profile，不使用系统默认应用')
    argv=[cli,'--profile',profile,'auth','status','--json']+(['--verify'] if verify else [])
    try:
        r=subprocess.run(argv,capture_output=True,text=True,timeout=20,check=False)
        d=json.loads(r.stdout)
    except (OSError,ValueError,subprocess.TimeoutExpired):
        raise RecruitError('飞书登录状态暂不可用，请在连接设置中检查') from None
    user=d.get('identities',{}).get('user',{})
    if expected_app_id and d.get('appId')!=expected_app_id:
        raise RecruitError('招聘profile的应用与已绑定招聘应用不一致，本次未访问业务数据')
    return {'available':r.returncode==0 and user.get('available') is True and user.get('verified') is not False and d.get('verified') is not False,'name':user.get('userName',''),
            'openId':user.get('openId',''),'status':user.get('status','unknown'),
            'appId':d.get('appId',''),'brand':d.get('brand','')}

class BaseClient:
    def __init__(self, cli, target, profile=None, expected_app_id=None, *, principal=None, tenant_key=None):
        self.cli=cli
        self.profile=profile
        self.identity='bot' if principal is not None else 'user'
        if not cli or not os.path.isfile(cli) or not os.access(cli,os.X_OK):
            raise RecruitError('请配置已安装的官方飞书CLI路径')
        if principal is None:
            self.actor=auth_status(cli,True,profile,expected_app_id)
            if not self.actor['available'] or not self.actor['openId']:
                raise RecruitError('请先完成本人飞书登录；当前不会使用应用身份代办')
        else:
            # 仅受控Host入口调用；不可向共享Agent暴露此模式或应用CLI/Shell权限。
            if not profile or not expected_app_id or not tenant_key or principal.get('appId')!=expected_app_id or principal.get('tenantKey')!=tenant_key or not re.fullmatch(r'ou_[A-Za-z0-9_-]+',principal.get('openId','')):
                raise RecruitError('员工身份与固定招聘应用/企业绑定不符')
            reply=subprocess.run([cli,'--profile',profile,'auth','status','--json'],capture_output=True,text=True,timeout=20,check=False)
            status=json.loads(reply.stdout)
            if reply.returncode or status.get('appId')!=expected_app_id or status.get('identities',{}).get('bot',{}).get('available') is not True:
                raise RecruitError('招聘应用身份未就绪，本次不借用个人登录')
            self.actor=copy.deepcopy(principal)
        if not target: raise RecruitError('请先绑定现有招聘多维表格链接')
        if target.startswith('https://'):
            from urllib.parse import urlsplit
            host=urlsplit(target).hostname or ''
            if not host.endswith(('.feishu.cn','.larkoffice.com')):
                raise RecruitError('招聘数据源须为企业飞书Base或Wiki链接')
            self.base_token=self.command('+url-resolve',['--url',target])['base_token']
        else:
            if not re.fullmatch(r'[A-Za-z0-9]+',target): raise RecruitError('Base标识格式不符')
            self.base_token=target

    def command(self, command, argv, cwd=None):
        try:
            r=subprocess.run([self.cli,'--profile',self.profile,'base',command,*argv,'--as',self.identity],cwd=cwd,capture_output=True,text=True,timeout=60,check=False)
        except subprocess.TimeoutExpired:
            raise RecruitError('飞书命令超时；写操作结果可能待核对，不能直接重试') from None
        try: data=json.loads(r.stdout if r.returncode==0 else r.stderr)
        except ValueError: raise RecruitError('飞书CLI没有返回预期结构；请核对原操作') from None
        # 当前CLI的记录NDJSON导出直接返回v1清单摘要，普通JSON命令仍要求ok/data信封。
        if r.returncode==0 and command in {'+record-list','+record-get'} and '--format' in argv and argv[argv.index('--format')+1]=='ndjson' and data.get('manifest_version')=='v1' and data.get('format')=='ndjson':
            return data
        if r.returncode or data.get('ok') is not True:
            error=data.get('error',{})
            if error.get('type')=='authorization': raise RecruitError('本人飞书授权或表访问权限不足，请检查授权')
            raise RecruitError('飞书命令未确认成功；请核对表结构和原操作')
        return data['data']

    def export(self, table, fields, record=None, limit=50, offset=0, where=None):
        # CLI只接受当前目录下的相对输出路径；manifest用于判断分页，不能把截断当全表。
        with tempfile.TemporaryDirectory(prefix='recruit-base-') as folder:
            os.chmod(folder,0o700)
            args=['--base-token',self.base_token,'--table-id',table,'--format','ndjson','--output','records.ndjson']
            for field in fields: args+=['--field-id',field]
            if record:
                for value in record if isinstance(record,list) else [record]: args+=['--record-id',value]
            else:
                args+=['--limit',str(limit),'--offset',str(offset)]
                if where: args+=['--filter-json',json.dumps(where,ensure_ascii=False)]
            self.command('+record-get' if record else '+record-list',args,cwd=folder)
            file=Path(folder)/'records.ndjson'; meta=Path(folder)/'records.manifest.json'
            if not file.is_file() or not meta.is_file():
                raise RecruitError('飞书未返回记录文件与manifest，不能把未知结果当空数据')
            rows=[json.loads(line) for line in file.read_text().splitlines() if line.strip()]
            manifest=json.loads(meta.read_text())
            if not isinstance(manifest.get('has_more'),bool) or manifest.get('records_count')!=len(rows):
                raise RecruitError('记录分页证据不完整，本次未作为完整数据')
            if manifest['has_more'] and (not isinstance(manifest.get('next_offset'),int) or manifest['next_offset']<=offset):
                raise RecruitError('飞书分页游标缺失或没有前进，本次不能继续翻页')
            if any(not isinstance(row,dict) or not isinstance(row.get('record_id'),str) for row in rows):
                raise RecruitError('飞书记录缺少真实record_id')
            return {'rows':rows,**{key:manifest.get(key) for key in ['has_more','next_offset','table_id','columns','rev','timezone']}}

    def list_records(self,table,fields,**kwargs): return self.export(table,fields,**kwargs)
    def get_record(self,table,record,fields=None):
        value=self.export(table,fields or [],record=record)
        if len(value['rows'])!=1 or value['rows'][0]['record_id']!=record: raise RecruitError('记录未唯一返回，可能已删除或无权访问')
        return value['rows'][0]
    def get_records(self,table,records,fields):
        if not records: return []
        value=self.export(table,fields,record=records)
        if value['has_more']: raise RecruitError('关联记录读取未完成，不能作为完整关联展示')
        return value['rows']
    def update_record(self,table,record,fields):
        return self.command('+record-upsert',['--base-token',self.base_token,'--table-id',table,'--record-id',record,'--json',json.dumps(fields,ensure_ascii=False)])

def member(client):
    actor=client.actor['openId']
    broker=getattr(client,'identity','user')=='bot'
    fields=['飞书人员','启用','招聘角色']+(['企业标识','应用内用户标识'] if broker else [])
    result=client.list_records('招聘成员与权限',fields,limit=200,
        where={'conditions':[['飞书人员','intersects',[{'id':actor}]]]})
    people=[r for r in result['rows'] if actor in ids(r.get('飞书人员'))]
    if result['has_more'] or len(people)!=1 or people[0].get('启用') is not True:
        raise RecruitError('本人招聘成员尚未唯一绑定并启用，请核对招聘成员与权限')
    if broker and (people[0].get('企业标识')!=client.actor['tenantKey'] or people[0].get('应用内用户标识')!=actor):
        raise RecruitError('招聘成员企业或应用内用户映射不符')
    role=option(people[0].get('招聘角色'))
    if role not in ROLES: raise RecruitError('本人招聘角色未授权')
    return role

def readable(client, row, access):
    return client.actor['openId'] in ids(row.get(access))

def visible_app(client, app_id):
    row=client.get_record('应聘记录',app_id,['应聘编号','可访问人员'])
    if not readable(client,row,'可访问人员'): raise AccessDenied('本人不在该应聘记录可访问人员中')
    return row

def read_view(client, view, limit=50, offset=0, kind=None):
    role=member(client); table,fields,access=VIEWS[view]
    if view not in ROLE_VIEWS[role]: raise RecruitError('当前招聘角色无权查看此视图')
    fields=list(fields)
    if view=='mailboxes': fields.remove('凭据引用')
    if view in {'mailboxes','templates','demands','positions'} and role not in HR|{'管理层查看'}:
        raise RecruitError('当前招聘角色不能查看该配置')
    conditions=[]
    if access: conditions.append([access,'intersects',[{'id':client.actor['openId']}]] )
    if role=='面试官' and view=='interviews': conditions.append(['面试官','intersects',[{'id':client.actor['openId']}]] )
    if role=='面试官' and view=='tasks': conditions.append(['任务类型','intersects',['面试反馈']])
    if view=='mailboxes':
        where={'logic':'or','conditions':[[field,'intersects',[{'id':client.actor['openId']}]] for field in ['飞书所有人','允许代理人员']]}
    else: where={'logic':'and','conditions':conditions}
    if kind and view=='tasks': where['conditions'].append(['任务类型','intersects',[kind]])
    projection=list(dict.fromkeys(fields+([access] if access else [])))
    data=client.list_records(table,projection,limit=limit,offset=offset,where=where)
    rows=data['rows']
    if access: rows=[row for row in rows if readable(client,row,access)]
    if role=='面试官' and view=='interviews': rows=[row for row in rows if readable(client,row,'面试官')]
    if role=='面试官' and view=='tasks': rows=[row for row in rows if row.get('任务类型')==['面试反馈']]
    if view=='mailboxes': rows=[row for row in rows if any(readable(client,row,f) for f in ['飞书所有人','允许代理人员'])]
    if view in {'tasks','interviews','offers'}:
        # 待办也复核当前应聘权限；旧处理人归属不能保留已被撤销的候选人访问权。
        linked=set().union(*(ids(row.get('关联应聘')) for row in rows)) if rows else set()
        apps=client.get_records('应聘记录',sorted(linked),['可访问人员'])
        visible={row['record_id'] for row in apps if readable(client,row,'可访问人员')}
        rows=[row for row in rows if len(ids(row.get('关联应聘')))==1 and ids(row.get('关联应聘'))<=visible]
    # manifest可能含被过滤记录的样例/统计，只返回核权后的固定投影，不传播内部ACL。
    rows=[{key:copy.deepcopy(row.get(key)) for key in ['record_id',*fields]} for row in rows]
    return {**{key:data.get(key) for key in ['has_more','next_offset']},'rows':rows,'view':view,'table':table,'fields':fields,'actor':{'name':client.actor.get('userName',client.actor.get('name','')),'role':role},'scope':'本人授权范围内的当前页','limit':limit}

def snapshot(task):
    return {key:copy.deepcopy(task.get(key)) for key in TASK_FIELDS}

def task_access(client, task):
    role=member(client)
    if role=='管理层查看' or not readable(client,task,'处理人'): raise RecruitError('只能处理本人负责的招聘待办')
    if role=='面试官' and task.get('任务类型')!=['面试反馈']: raise RecruitError('面试官只能处理本人面试反馈')
    applications=ids(task.get('关联应聘'))
    if len(applications)!=1: raise RecruitError('待办必须唯一关联一条应聘，不能流转')
    for app in applications: visible_app(client,app)

def prepare_task(client,record,result,note):
    task=client.get_record('招聘待办',record,TASK_FIELDS)
    task_access(client,task)
    if option(task.get('状态')) not in {'待处理','处理中'}: raise RecruitError('待办当前不处于可处理状态')
    kind=option(task.get('任务类型'))
    if result not in RESULTS.get(kind,[]): raise RecruitError('处理结论不符合该类待办')
    if not isinstance(note,str) or not note.strip() or len(note)>2000: raise RecruitError('请填写1至2000字的处理说明')
    version=task.get('任务版本')
    if not isinstance(version,int) or isinstance(version,bool) or version<0: raise RecruitError('任务版本未初始化，不能安全写回')
    value={'base':client.base_token,'actor':client.actor['openId'],'app_id':client.actor['appId'],'tenant_key':client.actor.get('tenantKey'),'record_id':record,'before':snapshot(task),
        'result':result,'note':note.strip(),'prepared_at':int(time.time())}
    value['confirmation']=digest(value)
    return value

def same_value(field, actual, expected):
    if field=='完成时间' and isinstance(actual,str) and isinstance(expected,str):
        try: return dt.datetime.fromisoformat(actual.replace('Z','+00:00'))==dt.datetime.fromisoformat(expected.replace('Z','+00:00'))
        except ValueError: return False
    return actual==expected

def confirm_task(client,preview,receipt_directory):
    receipt_directory.mkdir(parents=True,exist_ok=True,mode=0o700)
    task_key=digest([client.actor.get('tenantKey'),client.actor['appId'],client.base_token,preview.get('record_id')])
    lock_path=receipt_directory/(task_key+'.lock')
    if lock_path.is_symlink(): raise RecruitError('待办处理锁不是安全普通文件')
    try: handle=os.open(lock_path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    except FileExistsError: raise RecruitError('本机已有此待办的处理或中断记录，请先核对原操作') from None
    try:
        os.close(handle)
        return _confirm_task(client,preview,receipt_directory,task_key)
    finally: lock_path.unlink()

def _confirm_task(client,preview,receipt_directory,task_key):
    expected={k:v for k,v in preview.items() if k!='confirmation'}
    if digest(expected)!=preview.get('confirmation'): raise RecruitError('确认内容已变化，请重新预览')
    if preview['base']!=client.base_token or preview['actor']!=client.actor['openId'] or preview['app_id']!=client.actor['appId'] or preview.get('tenant_key')!=client.actor.get('tenantKey'): raise RecruitError('确认与当前Base、企业、应用或本人身份不符')
    record=preview['record_id']; task=client.get_record('招聘待办',record,TASK_FIELDS)
    task_access(client,task)
    operation=digest({k:preview[k] for k in ['tenant_key','app_id','base','actor','record_id','before','result','note']})
    receipt=receipt_directory/(operation+'.json')
    pointer=receipt_directory/(task_key+'.pending.json')
    receipt_directory.mkdir(parents=True,exist_ok=True,mode=0o700)
    if receipt.is_symlink(): raise RecruitError('操作凭证不是安全普通文件')
    if pointer.is_symlink(): raise RecruitError('待办未决凭证不是安全普通文件')
    if pointer.exists():
        pending=json.loads(pointer.read_text())
        if pending['status']=='pending' and not receipt.exists() and pending['operation']==operation:
            raise RecruitError('待办有未完成的本机凭证，请先核查原操作，不重新提交')
        if pending['operation']!=operation:
            if pending['status']!='confirmed': raise RecruitError('此待办有尚未核实的原操作，修改说明也不能再次提交')
    if receipt.exists():
        prior=json.loads(receipt.read_text())
        update=prior['update']
        if prior['operation']!=operation: raise RecruitError('原操作凭证不匹配')
        if all(same_value(k,task.get(k),v) for k,v in update.items()):
            private_json(pointer,{'operation':operation,'status':'confirmed'})
            return {'status':'confirmed','record_id':record,'operation':operation,'notice':'已读回原操作，本次未重复提交'}
        raise RecruitError('原操作结果待核对或记录已变化；请查看原待办，本次不会重复提交')
    if time.time()-preview['prepared_at']>600: raise RecruitError('预览已超过10分钟，请重新核对')
    if snapshot(task)!=preview['before']: raise RecruitError('待办归属、状态或内容已变化，请重新预览')
    if option(task.get('状态')) not in {'待处理','处理中'} or preview['result'] not in RESULTS.get(option(task.get('任务类型')),[]):
        raise RecruitError('待办状态或处理结论不符合当前业务规则')
    if not isinstance(preview['note'],str) or not preview['note'].strip() or len(preview['note'])>2000:
        raise RecruitError('处理说明不符合要求')
    if not isinstance(task.get('任务版本'),int) or isinstance(task['任务版本'],bool) or task['任务版本']<0:
        raise RecruitError('任务版本不符合要求')
    update={'状态':['已完成'],'处理结果':preview['result'],'结果说明':preview['note'],
        '任务版本':task['任务版本']+1,'完成时间':dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')}
    # 永久pending先落盘；CLI超时后只读回核查，不重放更新。此约束只覆盖固定单机执行身份。
    private_json(pointer,{'operation':operation,'status':'pending'})
    private_json(receipt,{'operation':operation,'status':'pending','update':update},exclusive=True)
    try: client.update_record('招聘待办',record,update)
    except RecruitError: pass
    try: actual=client.get_record('招聘待办',record,TASK_FIELDS)
    except RecruitError: raise RecruitError('已保留原操作凭证，飞书结果待核对，不能重发') from None
    if not all(same_value(k,actual.get(k),v) for k,v in update.items()): raise RecruitError('原待办尚未读回目标结果；操作凭证已保留，不能重发')
    private_json(receipt,{'operation':operation,'status':'confirmed','update':update})
    private_json(pointer,{'operation':operation,'status':'confirmed'})
    return {'status':'confirmed','record_id':record,'operation':operation,'notice':'待办结果已写回并读回；后续派单和应聘阶段单独办理'}

def main():
    parser=argparse.ArgumentParser(description='飞书招聘独立CLI，无HR服务依赖')
    parser.add_argument('action',choices=['status','read','prepare-task','confirm-task',*VIEWS])
    parser.add_argument('--base-token',default=os.environ.get('SHIGUANG_RECRUITMENT_BASE_TOKEN'))
    parser.add_argument('--lark-cli',default=os.environ.get('SHIGUANG_LARK_CLI') or shutil.which('lark-cli'))
    parser.add_argument('--lark-profile',default=os.environ.get('SHIGUANG_LARK_PROFILE'))
    parser.add_argument('--expected-app-id',default=os.environ.get('SHIGUANG_LARK_APP_ID'))
    parser.add_argument('--view',choices=VIEWS,default='tasks'); parser.add_argument('--limit',type=int,default=50); parser.add_argument('--offset',type=int,default=0)
    parser.add_argument('--kind',choices=['简历初筛','约面联系','面试反馈','归岗确认'])
    parser.add_argument('--record-id');parser.add_argument('--result');parser.add_argument('--note')
    parser.add_argument('--preview',type=Path);parser.add_argument('--receipt-dir',type=Path,default=Path.home()/'.local/state/shiguang-recruitment/operations')
    args=parser.parse_args()
    if not args.lark_cli: raise RecruitError('请先配置官方飞书CLI')
    if args.action=='status': result=auth_status(args.lark_cli,profile=args.lark_profile,expected_app_id=args.expected_app_id)
    else:
        if not 1<=args.limit<=200 or args.offset<0: raise RecruitError('分页范围不正确')
        client=BaseClient(args.lark_cli,args.base_token,args.lark_profile,args.expected_app_id)
        if args.action in VIEWS or args.action=='read': result=read_view(client,args.view if args.action=='read' else args.action,args.limit,args.offset,args.kind)
        elif args.action=='prepare-task':
            if not args.record_id or not args.result or not args.preview: raise RecruitError('请提供真实待办ID、结论、说明与预览路径')
            result=prepare_task(client,args.record_id,args.result,args.note); private_json(args.preview,result,exclusive=True)
        else:
            if not args.preview: raise RecruitError('请指定本人已核对的预览文件')
            result=confirm_task(client,json.loads(args.preview.read_text()),args.receipt_dir)
    print(json.dumps(result,ensure_ascii=False))

if __name__=='__main__':
    try: main()
    except (RecruitError,OSError,ValueError,KeyError,TypeError) as exc:
        print(json.dumps({'error':str(exc)},ensure_ascii=False));sys.exit(1)
