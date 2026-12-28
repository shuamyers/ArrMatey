use idevice::afc::{AfcClient, opcode::AfcFopenMode};
use idevice::house_arrest::HouseArrestClient;
use idevice::installation_proxy::InstallationProxyClient;
use idevice::remote_pairing::{RemotePairingClient, RpPairingFile, RpPairingSocket};
use idevice::{RsdService, utils::installation};
use sha2::{Digest, Sha256};
use std::error::Error;
use std::path::Path;
use tokio::io::AsyncReadExt;

type Result<T> = std::result::Result<T, Box<dyn Error>>;

#[tokio::main]
async fn main() {
    // 1: no install attempted. 2: upgrade failed. 3: upgrade reported success, readback failed.
    let mut stage = 1;
    if let Err(error) = run(&mut stage).await {
        eprintln!("{error}");
        std::process::exit(stage);
    }
}

async fn run(stage: &mut i32) -> Result<()> {
    let args: Vec<String> = std::env::args().collect();
    let [_, mode, ip, port, pairing_path, pairing_host, udid, bundle, rest @ ..] = args.as_slice() else {
        return Err("Expected mode, address, port, pairing record, pairing host, UDID, and bundle".into());
    };
    let package = match (mode.as_str(), rest) {
        ("inventory", []) => None,
        ("upgrade", [ipa, build, previous_path]) => Some((ipa, build, previous_path, false)),
        // Close to expiry, the server may ignore a stale "in use" receipt.
        ("upgrade", [ipa, build, previous_path, flag]) if flag == "ignore-receipt" => {
            Some((ipa, build, previous_path, true))
        }
        _ => return Err("Invalid command arguments".into()),
    };
    let mut pairing = RpPairingFile::read_from_file(pairing_path).await?;
    let socket = tokio::net::TcpStream::connect((ip.as_str(), port.parse::<u16>()?)).await?;
    let mut remote = RemotePairingClient::new(RpPairingSocket::new(socket), pairing_host, &mut pairing);
    let (mut handle, mut handshake) = remote.start_tunnel(ip).await?;
    if handshake.properties.get("UniqueDeviceID").and_then(|v| v.as_string()) != Some(udid) {
        return Err("Wrong iPhone".into());
    }

    async fn app_metadata(proxy: &mut InstallationProxyClient, bundle: &str) -> Result<plist::Dictionary> {
        let apps = proxy.get_apps(Some("User"), None).await?;
        apps.get(bundle).and_then(|app| app.as_dictionary()).cloned()
            .ok_or_else(|| "Arrmada is missing".into())
    }

    let mut proxy = InstallationProxyClient::connect_rsd(&mut handle, &mut handshake).await?;
    let mut app = app_metadata(&mut proxy, bundle).await?;
    let house = HouseArrestClient::connect_rsd(&mut handle, &mut handshake).await?;
    let mut afc = house.vend_container(bundle).await?;
    let mut lifecycle = read_lifecycle(&mut afc).await;
    if let Some((ipa, build, previous_path, ignore_receipt)) = package {
        if app.get("CFBundleVersion").and_then(|v| v.as_string()) != Some(build)
            || app.get("Path").and_then(|v| v.as_string()) != Some(previous_path)
            || (!ignore_receipt
                && (lifecycle["build"].as_str() != Some(build)
                    || lifecycle["backgrounded"].as_bool() != Some(true)))
        {
            return Err("Installed release or background status changed before upgrade".into());
        }
        drop(afc);
        *stage = 2;
        installation::upgrade_package_with_callback_rsd(
            &mut handle, &mut handshake, Path::new(ipa), None,
            |(_, _): (u64, ())| async {}, (),
        ).await?;
        *stage = 3;
        let mut proxy = InstallationProxyClient::connect_rsd(&mut handle, &mut handshake).await?;
        app = app_metadata(&mut proxy, bundle).await?;
        let house = HouseArrestClient::connect_rsd(&mut handle, &mut handshake).await?;
        afc = house.vend_container(bundle).await?;
        lifecycle = read_lifecycle(&mut afc).await;
    }

    let raw = read_file(&mut afc, &format!("Library/Preferences/{bundle}.plist"), 1024 * 1024).await?;
    plist::Value::from_reader(std::io::Cursor::new(&raw))?
        .as_dictionary().ok_or("Invalid preference file")?;
    let field = |key: &str| app.get(key).and_then(|v| v.as_string()).unwrap_or("");
    println!("{}", serde_json::json!({
        "udid": udid, "bundle_id": bundle, "build_version": field("CFBundleVersion"),
        "bundle_path": field("Path"), "container_path": field("Container"),
        "preferences_sha256": format!("{:x}", Sha256::digest(&raw)),
        "lifecycle": lifecycle,
    }));
    Ok(())
}

async fn read_lifecycle(afc: &mut AfcClient) -> serde_json::Value {
    match read_file(afc, "Library/Application Support/arrmada-renewal-status.json", 4096).await {
        Ok(data) => serde_json::from_slice(&data).unwrap_or_default(),
        Err(_) => serde_json::Value::Null,
    }
}

async fn read_file(afc: &mut AfcClient, path: &str, limit: u64) -> Result<Vec<u8>> {
    let mut file = afc.open(path, AfcFopenMode::RdOnly).await?;
    let mut raw = Vec::new();
    (&mut file).take(limit + 1).read_to_end(&mut raw).await?;
    file.close().await?;
    if raw.len() as u64 > limit {
        return Err("Unexpected device file size".into());
    }
    Ok(raw)
}
