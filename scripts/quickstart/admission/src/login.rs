//! Run the client side of one disposable test login over the parent's private pipes.
//! The parent performs the verified HTTPS requests and retains the resulting session.
use super::{STANDARD, Suite, api_host, field};
use base64::Engine as _;
use opaque_ke::{ClientLogin, ClientLoginFinishParameters, CredentialResponse, Identifiers};
use rand::{SeedableRng as _, rngs::{StdRng, SysRng}};
use serde_json::Value;
use std::io::{self, BufRead as _, Write as _};

pub fn proof(email: &str) -> Result<(), String> {
    let password = b"quickstart-disposable-registration-password";
    let mut rng = StdRng::try_from_rng(&mut SysRng).map_err(|_| "System randomness unavailable")?;
    let client = ClientLogin::<Suite>::start(&mut rng, password).map_err(|_| "OPAQUE login start failed")?;
    println!("{}", STANDARD.encode(client.message.serialize()));
    io::stdout().flush().map_err(|_| "client pipe closed")?;
    let mut response = String::new();
    io::stdin().lock().read_line(&mut response).map_err(|_| "server pipe closed")?;
    let fields: Value = serde_json::from_str(&response).map_err(|_| "invalid server response")?;
    let bytes = STANDARD.decode(field(&fields, "credential_response")?).map_err(|_| "invalid response encoding")?;
    let message = CredentialResponse::<Suite>::deserialize(&bytes).map_err(|_| "invalid OPAQUE response")?;
    let server = api_host();
    let identifiers = Identifiers { client: Some(email.as_bytes()), server: Some(server.as_bytes()) };
    let ksf = argon2::Argon2::default();
    let params = ClientLoginFinishParameters::new(None, identifiers, Some(&ksf));
    let result = client.state.finish(&mut rng, password, message, params).map_err(|_| "OPAQUE login failed")?;
    println!("{}", STANDARD.encode(result.message.serialize()));
    Ok(())
}
