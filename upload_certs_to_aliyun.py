import datetime
import json
import os
import time
from aliyunsdkcore.client import AcsClient
from aliyunsdkcore.request import CommonRequest
from aliyunsdkcdn.request.v20180510 import SetCdnDomainSSLCertificateRequest

CAS_DOMAIN = 'cas.aliyuncs.com'
CAS_VERSION = '2020-04-07'
DEPLOY_TIMEOUT_SECONDS = 300
DEPLOY_POLL_SECONDS = 10


def get_env_var(key):
    value = os.getenv(key)
    if not value:
        raise EnvironmentError(f"Environment variable {key} not set")
    return value


def split_csv(value):
    return [item.strip() for item in value.split(',') if item.strip()]


def file_exists_and_not_empty(file_path):
    expanded_path = os.path.expanduser(file_path)
    return os.path.isfile(expanded_path) and os.path.getsize(expanded_path) > 0


def read_pem(file_path):
    expanded_path = os.path.expanduser(file_path)
    if not file_exists_and_not_empty(expanded_path):
        raise FileNotFoundError(f"Certificate file is missing or empty: {expanded_path}")
    with open(expanded_path, 'r') as f:
        return f.read()


def cas_call(client, action, query=None, body=None):
    request = CommonRequest()
    request.set_accept_format('json')
    request.set_domain(CAS_DOMAIN)
    request.set_method('POST')
    request.set_protocol_type('https')
    request.set_version(CAS_VERSION)
    request.set_action_name(action)
    for key, value in (query or {}).items():
        request.add_query_param(key, str(value))
    for key, value in (body or {}).items():
        request.add_body_params(key, value)
    raw = client.do_action_with_exception(request)
    text = raw.decode('utf-8')
    print(f'{action}: {text[:2000]}')
    return json.loads(text)


def extract_list(result, key):
    value = result.get(key)
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        for inner in value.values():
            if isinstance(inner, list):
                return inner
    return []


def build_cert_name(cdn_domain):
    stamp = datetime.datetime.now().strftime('%Y%m%d%H%M%S')
    slug = ''.join(ch if ch.isalnum() else '-' for ch in cdn_domain.lower()).strip('-')
    slug = slug[:40] or 'cert'
    return f'{slug}-{stamp}'[:63]


def upload_to_cdn(client, domain_name, cert, key):
    request = SetCdnDomainSSLCertificateRequest.SetCdnDomainSSLCertificateRequest()
    request.set_DomainName(domain_name)
    request.set_CertName(domain_name + datetime.datetime.now().strftime("%Y%m%d"))
    request.set_CertType('upload')
    request.set_SSLProtocol('on')
    request.set_SSLPub(cert)
    request.set_SSLPri(key)
    request.set_CertRegion('cn-hangzhou')
    response = client.do_action_with_exception(request)
    print(str(response, encoding='utf-8'))


def select_contact_id(client, email):
    result = cas_call(client, 'ListContact', {'CurrentPage': 1, 'ShowSize': 50})
    contacts = extract_list(result, 'ContactList')
    if not contacts:
        raise EnvironmentError(
            '数字证书管理服务里还没有联系人。请先在阿里云证书控制台添加一个联系人，否则无法自动部署。'
        )
    wanted = (email or '').strip().lower()
    for contact in contacts:
        if wanted and (contact.get('Email') or '').strip().lower() == wanted:
            return contact['ContactId']
    return contacts[0]['ContactId']


def resolve_certificate_id(client, cert_name, uploaded_cert_id):
    result = cas_call(client, 'ListUserCertificateOrder', {
        'Keyword': cert_name,
        'CurrentPage': 1,
        'ShowSize': 50,
    })
    for order in extract_list(result, 'CertificateOrderList'):
        if order.get('Name') == cert_name and order.get('CertificateId'):
            return order['CertificateId']
    return uploaded_cert_id


def list_cloud_resources(client, keyword):
    found = []
    page = 1
    show_size = 50
    while page <= 20:
        result = cas_call(client, 'ListCloudResources', {
            'CloudName': 'aliyun',
            'Keyword': keyword,
            'CurrentPage': page,
            'ShowSize': show_size,
        })
        rows = extract_list(result, 'Data')
        found.extend(rows)
        total = int(result.get('Total') or 0)
        if not rows or page * show_size >= total:
            break
        page += 1
    return found


def domain_matches(resource_domain, cdn_domain, apex):
    resource_domain = (resource_domain or '').strip().lower().rstrip('.')
    cdn_domain = cdn_domain.strip().lower().rstrip('.')
    apex = apex.strip().lower().rstrip('.')
    return resource_domain == cdn_domain or resource_domain == f'*.{apex}'


def matching_resource_ids(client, apex, cdn_domain):
    keywords = [cdn_domain]
    wildcard = f'*.{apex.strip().lower()}'
    if wildcard not in keywords:
        keywords.append(wildcard)
    matched = {}
    for keyword in keywords:
        for resource in list_cloud_resources(client, keyword):
            if not domain_matches(resource.get('Domain'), cdn_domain, apex):
                continue
            resource_id = resource.get('Id')
            if resource_id is not None:
                matched[str(resource_id)] = resource
    return matched


def wait_until_deployed(client, job_id):
    deadline = time.time() + DEPLOY_TIMEOUT_SECONDS
    while time.time() < deadline:
        listed = cas_call(client, 'ListDeploymentJob', {
            'JobType': 'user',
            'CurrentPage': 1,
            'ShowSize': 50,
        })
        status = None
        for job in extract_list(listed, 'Data'):
            if str(job.get('Id')) == str(job_id):
                status = job.get('Status')
                break
        counts = cas_call(client, 'DescribeDeploymentJobStatus', {'JobId': job_id})
        success = int(counts.get('SuccessCount') or 0)
        failed = int(counts.get('FailedCount') or 0)
        workers = int(counts.get('WorkerCount') or 0)
        print(
            f'deploy job {job_id} status={status} workers={workers} '
            f'success={success} failed={failed}'
        )
        if status == 'success' or (workers and success >= workers and not failed):
            return
        if status == 'error' or failed:
            raise RuntimeError(
                f'证书部署失败，任务 {job_id}，status={status}，failed={failed}'
            )
        time.sleep(DEPLOY_POLL_SECONDS)
    raise TimeoutError(f'证书部署任务 {job_id} 在 5 分钟内没有完成')


def deploy_to_cloud_products(client, apex, cdn_domain, cert, key, contact_id):
    resources = matching_resource_ids(client, apex, cdn_domain)
    if not resources:
        raise RuntimeError(
            f'证书服务里没有找到域名 {cdn_domain} 或 *.{apex} 的云产品资源，无法自动替换证书。'
        )
    described = ', '.join(
        f"{item.get('CloudProduct')}:{item.get('Domain')}:{item.get('Id')}"
        for item in resources.values()
    )
    print(f'deploy {cdn_domain} to {described}')

    cert_name = build_cert_name(cdn_domain)
    uploaded = cas_call(client, 'UploadUserCertificate', body={
        'Name': cert_name,
        'Cert': cert,
        'Key': key,
    })
    uploaded_cert_id = uploaded.get('CertId')
    if not uploaded_cert_id:
        raise RuntimeError(f'上传证书没有返回 CertId: {uploaded}')
    certificate_id = resolve_certificate_id(client, cert_name, uploaded_cert_id)

    job_name = f'deploy-{cert_name}'[:63]
    created = cas_call(client, 'CreateDeploymentJob', {
        'Name': job_name,
        'JobType': 'user',
        'CertIds': certificate_id,
        'ResourceIds': ','.join(resources.keys()),
        'ContactIds': contact_id,
    })
    job_id = created.get('JobId')
    if not job_id:
        raise RuntimeError(f'创建部署任务没有返回 JobId: {created}')
    cas_call(client, 'UpdateDeploymentJobStatus', {
        'JobId': job_id,
        'Status': 'pending',
    })
    wait_until_deployed(client, job_id)


def main():
    access_key_id = get_env_var('ALIYUN_ACCESS_KEY_ID')
    access_key_secret = get_env_var('ALIYUN_ACCESS_KEY_SECRET')
    domains = split_csv(get_env_var('DOMAINS'))
    cdn_domains = split_csv(get_env_var('ALIYUN_CDN_DOMAINS'))
    if len(domains) != len(cdn_domains):
        raise EnvironmentError('DOMAINS 和 ALIYUN_CDN_DOMAINS 的数量不一致')

    client = AcsClient(access_key_id, access_key_secret, 'cn-hangzhou')
    contact_id = select_contact_id(client, os.getenv('EMAIL', ''))

    for apex, cdn_domain in zip(domains, cdn_domains):
        cert_path = f'~/certs/{apex}/fullchain.pem'
        key_path = f'~/certs/{apex}/privkey.pem'
        cert = read_pem(cert_path)
        key = read_pem(key_path)
        upload_to_cdn(client, cdn_domain, cert, key)
        deploy_to_cloud_products(client, apex, cdn_domain, cert, key, contact_id)


if __name__ == "__main__":
    main()
